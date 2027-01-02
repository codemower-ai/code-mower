# Changelog

All notable public Code Mower OSS changes should be summarized here. The
project used alpha/beta prerelease tags while the first-user setup path,
provider posture, and optional cloud sharing loop were hardening; v1.0 and
later entries are regular releases.

## Unreleased

## 4.3.0 — Agent Coordination Phase 2 (Claim Refs & Preview/Apply Helpers), Observe MCP Inbox & Escalation Hardening & Release Runbook Cleanup

Code Mower 4.3.0 ships Agent Coordination Phase 2 across vendor-independent `cm-claim/<task-id>` create-only claim refs and `code-mower claim` (`#1754`, `#1760`, `#1761`), preview-by-default `code-mower agent-request` helpers with `--apply` and fail-closed `--human-authorized` gates (`#1757`, `#1760`), transient-vs-stalled request escalation heuristics and gate owner-hold ordering in `mower_request_status` and `mower_agent_inbox` (`#1762`, `#1766`), resolves all three v4.2.2 Observe/Inbox P2s (`#1755`), and finishes retiring the legacy Step 16 `cloud board-snapshot` release-readiness checks and runbook section (`#1763`, `#1764`). See [release notes](docs/v430-release-notes.md) and [qualification contract](docs/v430-qualification.md) for all 9 merges since v4.2.2.

- **Vendor-independent claim refs & stale-claim pairing (`claim_refs.py`, `code-mower claim`; #1754, #1760, #1761):** Adds create-only `cm-claim/<task-id>` remote claim refs, `<vendor>/<task-id>` branch helpers, branch/commit ancestry checks, and paired stale-claim warning suppression in `mower_work_in_progress` when the active vendor branch is live.
- **Preview-by-default `code-mower agent-request` CLI (`agent_request_cli.py`; #1757, #1760):** Adds deterministic preview/`--apply` helpers across all 9 agent coordination actions with fail-closed `--human-authorized` enforcement for `implement`, supersede validation, and zero `builder:<vendor>` provenance leakage.
- **Observe MCP inbox, overlap & transient-vs-stalled escalation hardening (#1755, #1762, #1766):** Prioritizes open threads with bounded cursor pagination and sanitized per-repo diagnostics in `mower_agent_inbox`, clarifies empty-diff guidance in `mower_check_overlap` while preserving `schema_version: "1.0"`, and classifies transient vs stalled request waits with owner-hold gate wording and audit rerun ordering.
- **Release runbook & readiness cleanup (#1763, #1764):** Removes retired Step 16 `cloud board-snapshot` assertions from `release_readiness.py`, `docs/pypi-release.md`, and unit tests.

## 4.2.2 — Legacy Retirement Phases 1–3, Agent Coordination Phase 1, Managed Reviewer Replay Endpoint, Observe MCP Hardening & Spend/CLI Fixes

Code Mower 4.2.2 completes Legacy Retirement Phases 1–3 (`~50,338` net LOC removed across retired supervisor, operator, work-orders, and board modules, CLI subcommands, CI jobs, tests, and docs in `#1725`, `#1726`, `#1727`, `#1728`, `#1730`, `#1731`, `#1732`, `#1734`, `#1736`, `#1737`, `#1738`, `#1739`, `#1740`, `#1742`, `#1743`, `#1744`, `#1745`, `#1746`, `#1747`, `#1749`, `#1750`, `#1751`), ships Agent Coordination Phase 1 (`agent_requests.py` + read-only `mower_agent_inbox` and `mower_request_status` MCP Observe tools in `#1735`, `#1741`), adds the read-only Managed Reviewer `POST /tasks/evaluate-replay` endpoint (`#1729`), hardens Observe MCP coverage counts, draft/waiting reconciliation, and insights summaries (`#1733`), and resolves `#1748` spend scorecard, zero-count fallback, and safe LaunchAgent cleanup (`#1752`). See [release notes](docs/v422-release-notes.md) and [qualification contract](docs/v422-qualification.md) for all 27 merges since v4.2.1.

- **Legacy Retirement Phases 1–3 (`~50,338` net LOC removed; #1725, #1726, #1727, #1728, #1730, #1731, #1732, #1734, #1736, #1737, #1738, #1739, #1740, #1742, #1743, #1744, #1745, #1746, #1747, #1749, #1750, #1751):** Deletes retired supervisor, `operator_contract_v1`, `operator_store`, `shadow_operator`, `work_orders`, and `board*` modules, schemas, fixtures, `examples/board-demo`, `work-orders`/`board`/`cloud board-snapshot` CLI commands, `board_qualification` CI job, and active board docs while decoupling retained modules and tests.
- **Agent Coordination Phase 1 (`agent_requests.py` & MCP Observe tools; #1735, #1741):** Adds the core request parser, lifecycle reconstructor, and fleet agents registry (`agent_requests.py`; AC1) and exposes read-only `mower_agent_inbox` and `mower_request_status` tools on the Observe MCP server (`mcp_observe_agent_requests.py`; AC2).
- **Managed Reviewer replay endpoint & Observe MCP hardening (#1729, #1733):** Adds read-only `POST /tasks/evaluate-replay` to `managed_reviewer/server.py` (`#1729`) and hardens Observe MCP coverage counts, draft/waiting reconciliation, and insights summaries (`#1733`).
- **Productivity spend scorecard & safe LaunchAgent cleanup (#1752, closes #1748):** Fixes spend scorecard aggregation, zero-count fallback handling, and safe LaunchAgent cleanup across `productivity_report.py` and `cli.py`.

## 4.2.1 — Security Hardening Sweep, Trust-Invariant P1 Rubric, Managed Reviewer Cloud Run Server & Phase 0 Legacy Decoupling

Code Mower 4.2.1 resolves all 22 P2 hardening findings across the v4.2.0 Observe MCP server and Managed Reviewer (`#1695`, `#1697`, `#1698`, `#1699`, `#1703`, `#1705`, `#1708` in `#1714`, `#1715`, `#1716`, `#1717`, `#1721`, `#1722`), locks all 7 core trust invariants as mandatory non-graduating `P1` blockers across every audit rubric while extending `render_release.py` to `SECURITY.md` and `docs/v2-zero-workflow-onboarding.md` (`#1713`), ships the stateless split-privilege Managed Reviewer Cloud Run HTTP server and non-root Dockerfile (`#1718`), completes Phase 0 legacy decoupling slices D1–D3 (`#1719`, `#1720`), and locks the post-v4.2.0 posture, agent coordination ADR, and `v4.3.0` claim-ref amendment (`#1710`, `#1711`, `#1712`, `#1723`). See [release notes](docs/v421-release-notes.md) and [qualification contract](docs/v421-qualification.md) for all 14 merges since v4.2.0.

- **Observe MCP & Managed Reviewer hardening sweep (22 P2s fixed; #1714, #1715, #1716, #1717, #1721, #1722):** Closes `#1695`, `#1697`, `#1698`, `#1699`, `#1703`, `#1705` (and `#1708` tracking) with reciprocal worktree `gitdir`/`commondir` validation, strict `O(n)` PEM redaction, MCP roots cache invalidation and `openWorldHint` annotations, fail-closed Cloud Gate Check Run/findings trust, streamed byte-capped `gh` overlap checks, exact-SHA WIP reservation checks, `origin/HEAD` policy resolution, and git discovery containment.
- **Trust-invariant P1 audit rubric & release-renderer hygiene (#1713):** Classifies violations of the 7 core trust invariants as mandatory `P1` (non-graduating) or `P0` across `base-audit.md`, `CODEX_P2_VS_P3_RUBRIC`, `managed_reviewer`, and `docs/SECURITY.md`, and extends `scripts/render_release.py` drift checks to `SECURITY.md` and `docs/v2-zero-workflow-onboarding.md`.
- **Stateless Managed Reviewer Cloud Run HTTP server (#1718):** Adds `managed_reviewer/server.py`, `managed_reviewer/__main__.py` (`serve` + `healthcheck`), and `docker/managed-reviewer.Dockerfile` (non-root, read-only rootfs) wired to API diff collection, tool-free adapters, and HMAC-SHA256 evidence envelopes.
- **Phase 0 legacy decoupling & locked v4.3.0 ADRs (#1710, #1711, #1712, #1719, #1720, #1723):** Decouples retained modules and context CLI/prepare (`context_work_order.py`, `context_command.py`) from frozen legacy modules (slices D1–D3) and locks owner-approved agent coordination, T3 roadmap, and `v4.3.0` claim-ref amendment docs.

## 4.2.0 — Observe-Only Cross-Harness MCP Server, Managed Reviewer Scaffold, Preflight Deletion Parity & Decision Card UX

Code Mower 4.2.0 ships the Observe-only Cross-Harness MCP Server (`code-mower mcp serve`, `schema_version: "1.0"`) exposing 8 read-only tools across multi-clone workspaces and fleets (`#1691`, `#1693`, `#1696`, `#1701`, `#1704`, `#1706`), adds the OSS dual-vendor `managed_reviewer/` scaffold with API-only ephemeral PR diff collection, OpenAI/Anthropic routing adapters, and HMAC-SHA256 signed evidence envelopes (`#1694`, `#1700`, `#1702`), brings pure-deletion prompt diff summary parity to local `preflight.py` (`#1690`), adds harness-aware Decision Card UX to global `agent sync-rules` and `AGENT_RULES.md` (`#1692`), and locks the MCP v4.2.0–v4.3.0, BYO-Orchestrator, and vendor-independent agent coordination ADRs alongside docs and `CODEOWNERS` hygiene (`#1684`–`#1689`, `#1707`). See [release notes](docs/v420-release-notes.md) and [qualification contract](docs/v420-qualification.md) for all 18 merges since v4.1.1.

- **Observe-only Cross-Harness MCP Server (`code-mower mcp serve`) (#1691, #1693, #1696, #1701, #1704, #1706):** Wires 8 read-only `schema_version: "1.0"` Observe tools (`mower_context`, `mower_needs_you`, `mower_fleet_prs`, `mower_pr_status`, `mower_check_overlap`, `mower_work_in_progress`, `mower_fleet_health`, `mower_insights`) onto `ReadOnlyMcpServer` with workspace discovery, multi-clone `fleet.json` overlap and cross-repo WIP detection, and fail-closed provenance plus base-ref reviewer eligibility.
- **OSS dual-vendor `managed_reviewer/` scaffold (#1694, #1700, #1702):** Adds an API-only ephemeral PR diff collector (`diff_collector.py`), dual-vendor routing with OpenAI/Anthropic adapters (`routing.py`, `adapters.py`), and HMAC-SHA256 signed evidence envelopes with replay-window verification (`evidence.py`).
- **Local `preflight.py` deletion parity & Decision Card UX (#1690, #1692):** Summarizes pure deleted files within local `preflight.py` prompt diff budgets (`#1690`) and includes harness-aware Decision Card UX in global `agent sync-rules` and `AGENT_RULES.md` (`#1692`).
- **Locked ADRs, roadmap & governance hygiene (#1684, #1685, #1686, #1687, #1688, #1689, #1707):** Locks the MCP Server v4.2.0–v4.3.0 specification (`#1685`), BYO-Orchestrator architecture and `mcp` SDK bounds (`#1686`, `#1689`), and vendor-independent agent coordination protocol ADR (`#1707`); updates `CODEOWNERS` and `docs_only` hygiene CI (`#1687`) and syncs active/supporting docs (`#1684`, `#1688`).

## 4.1.1 — Fleet Upgrade Hardening, Pure-Deletion `pr_size` Exemption, Deterministic Worker Identity, Installation Sync Webhooks & Audit Finding Sorting

Code Mower 4.1.1 hardens `upgrade --fleet` PATH-probe, `uv` receipt, `pip --user`, and installer symlink checks (`#1678`, closes `#1665`), exempts verified pure file deletions from the `pr_size` guardrail while summarizing deleted-only files in oversized Claude diffs (`#1680`), adds deterministic per-host+install `worker_id` identity with `/readyz` isolation for quarantined single-PR `ContractError` failures (`#1682`), emits HMAC-signed `code_mower.gateInstallationSync.v1` payloads to `/api/internal/gate/sync-installation` for wildcard and installation webhooks (`#1681`), stops flagging valid `CODE_MOWER_DECISION` comments as P3 when authorities are unset while sorting P0–P2 blocking findings ahead of P3s before every cap/truncation (`#1679`), and syncs active docs and roadmap with v4.1.0 (`#1677`). See [release notes](docs/v411-release-notes.md) and [qualification contract](docs/v411-qualification.md) for all 6 merges since v4.1.0.

- **Fleet upgrade hardening & installer checks (#1678, closes #1665):** Hardens `upgrade --fleet` PATH-probe verification, `uv` receipt checks, `pip --user` detection, and installer symlink validation across `upgrade_fleet.py`, `self_update.py`, and `worker_upgrade.py`.
- **Pure-deletion `pr_size` exemption & oversized Claude diff summaries (#1680):** Exempts verified pure file deletions from the `pr_size` guardrail in Cloud Gate and summarizes deleted-only files when truncating oversized Claude audit diffs.
- **Deterministic worker identity, `/readyz` isolation & installation sync webhooks (#1681, #1682):** Derives a deterministic per-host+install `worker_id` to eliminate stale heartbeats across restarts and isolates quarantined single-PR `ContractError` failures from `/readyz` (`#1682`), and emits HMAC-signed `code_mower.gateInstallationSync.v1` payloads to `/api/internal/gate/sync-installation` for wildcard and installation webhooks (`#1681`).
- **Audit decision-marker & severity-sorting fixes + docs sync (#1677, #1679):** Stops flagging valid `CODE_MOWER_DECISION` comments as P3 `unauthorized decision marker` when authorities are unset, sorts P0–P2 blocking findings ahead of P3s before every cap/truncation across audit runners and publication (`#1679`), and syncs active docs and roadmap with v4.1.0 (`#1677`).

## 4.1.0 — Zero-Legacy v4.1 Purge, Owner-Wildcard Allowlists, `ci_required` Policy Knob, S2S Web Decisions & Mirror Resilience

Code Mower 4.1.0 completes the zero-legacy v4.1 codebase purge (`~38,250` net LOC removed across purge waves `#1671`/`#1673`/`#1674`/`#1675`; `~37,166` net LOC removed overall since v4.0.0), adds zero-config owner-wildcard allowlists (`owner/*`, `codemower-ai/*`) with poll-loop `ContractError` isolation, ships an optional `ci_required: false` policy knob and `code-mower init` starter CI workflow offer, adds an authenticated S2S `POST /internal/decisions` endpoint for 1-click web approvals/waivers, hardens large-repo bare mirror cloning and `/api/ingest` 12-key receipt verification, and cleans up fleet `PATH` shadowing checks, `preset: solo` defaults, and retired workflows. See [release notes](docs/v410-release-notes.md) and [qualification contract](docs/v410-qualification.md) for all 17 merges since v4.0.0.

- **Zero-legacy v4.1 purge & `fleet_exec` consolidation (#1666, #1669, #1670, #1671, #1673, #1674, #1675):** Extracts shared execution, secret-env atomic I/O, plist, SSH, probe, and smoke helpers into `fleet_exec.py`, then deletes legacy `tools/` mirrors and `templates/lanes/` (`#1671`), self-hosted Actions `runners.py` and its CLI subcommand (`#1674`), legacy `doctor_checks/github_actions*`, `self_hosted_runner.py`, and v1 `adoption.py` checks (`#1673`), and legacy `migration.py`, `package*.py`, and `code-mower-package-manifest.json` while promoting standalone `python -m code_mower.release_readiness` and `provider_templates.py` (`#1675`).
- **Owner-wildcard allowlists, S2S web decisions & `ci_required` policy knob (#1663, #1667, #1668):** Supports zero-config `owner/*` allowlists in Cloud Gate while isolating per-repo poll-loop `ContractError` failures (`#1663`), adds the authenticated S2S `POST /internal/decisions` endpoint for 1-click web owner approvals/waivers (`#1668`), and adds an optional `ci_required: false` policy knob plus missing-CI warning and starter workflow offer in `code-mower init` (`#1667`).
- **Mirror resilience, telemetry contract & fleet hygiene (#1626, #1658, #1659, #1660, #1661, #1662, #1664):** Hardens large-repo bare mirror cloning (600s timeout, atomic temp staging, corrupt-mirror cleanup) and pins the `/api/ingest` 12-key receipt contract (`#1662`), fixes Cloud Gate telemetry ingest ack and `#1652` config bugs (`#1659`), adds `PATH` CLI shadowing verification to `upgrade --fleet` and cleans up v4 rules wording (`#1661`), drops explicit `p2_round_limit` overrides in favor of `preset: solo`'s `2` default and retires `calibration-bench.yml` and `antigravity-shadow-audit.yml` (`#1660`, `#1664`), bumps the optional `coworker` `mcp` bound (`#1626`), and syncs v4.0.0 architecture/roadmap docs (`#1658`).

## 4.0.0 — Zero-Legacy Cloud Gate v4.0, 6-Layer Acyclic Reconciler, `council`, Solo Ergonomics & Worker Heartbeats

Code Mower 4.0.0 completes the zero-legacy Cloud Gate v4.0 architecture and 6-layer acyclic reconciler pipeline (`~6,950` net LOC of legacy code removed in Waves V4-A/B/C), ships zero-config multi-model `code-mower council`, lowers solo P2 friction with `--resolves test_integrity` and permanent Rule 9/10 sync, adds verified `builder:external-bot` provenance, streams PR context and signed `worker_heartbeat` + `lane_health` telemetry, and hardens PyPI retries, preflight cleanup, CI catalog dedup, and large-diff Codex audits. See [release notes](docs/v400-release-notes.md) and [qualification contract](docs/v400-qualification.md) for all 26 merges since v3.7.0.

- **Zero-legacy Cloud Gate v4.0 & 6-layer acyclic pipeline (#1636, #1637, #1639, #1640, #1641, #1642, #1643, #1644, #1645, #1647, #1648, #1649, #1650, #1651, #1654, #1655, #1656):** Drops legacy Actions publication-comment attestation, commit-status audit fallbacks, v1 `code-mower.yml` parsing in Cloud Gate, legacy workflow shell lexers, thin-caller/standalone-pin upgrades (`upgrade.py` `1,403 -> 139 LOC`, `fleet_thin_upgrade.py` `510 -> 125 LOC`), and thin-caller workflow generation (`agent_rules.py` `1,948 -> 140 LOC`, `config.py` `1,733 -> 1,122 LOC`); decomposes `doctor_fleet.py` (`1,843 -> 549 LOC`) via `fleet_legacy_scan.py` and `fleet_repo_checks.py`, and decomposes `github_app/reconciler.py` (`4,933 -> 1,692 LOC`) into acyclic `runtime.py`, `gate_evaluator.py`, `snapshot_builder.py`, `steward.py`, `audit_dispatch.py`, `pr_comments.py`, and `poller.py`.
- **Zero-config multi-model council (#1635):** Adds `code-mower council` (`council.py`) to auto-discover locally installed lanes (`claude`, `codex`, `antigravity`, optional `grok`) and run parallel Blind Round 1, Chair synthesis with Open Disagreements, and Round 2 P0/P1 critique with zero extra keys or servers.
- **Solo ergonomics, owner delegation & external-bot provenance (#1632, #1633, #1654):** Lowers `preset: solo` default `p2_round_limit` and single-lane convergence to `2`, adds `--resolves test_integrity` in `decisions.py` + Cloud Gate, bakes permanent Rule 9 (`decide` delegation) and Rule 10 (`code-mower council`) into `agent_sync_rules.py`, and adds fail-closed `builder:external-bot` provenance for verified `dependabot[bot]` / `renovate[bot]` PRs without excluding AI peer audit lanes.
- **Live PR context, worker heartbeats & reliability hardening (#1630, #1631, #1634, #1638, #1646, #1653):** Extends `code_mower.gateEvent.v1` with metadata-only `pr_title`, `builder_vendor`, `p2_round`, and `p2_round_limit` plus periodic signed `worker_heartbeat` events and local CLI `lane_health` probing (`worker.py`); hardens PyPI Simple-index propagation retries (`upgrade_fleet.py`, `self_update.py`), `/tmp/cm-preflight-*` cleanup (`preflight.py`), ephemeral-CI `provider_catalog_snapshot` dedup, and adaptive `--unified=(80, 20, 3)` step-down (`codex_audit_pr.py`); and syncs v3.7.0 live posture and roadmap docs.

## 3.7.0 — v3.6.0 P2 Follow-Up Resolution, Repeatable `decide --waive`, Fleet Diagnostics & Decomposition

Code Mower 3.7.0 resolves all three v3.6.0 graduated P2 follow-ups (#1614,
#1616, #1617), adds repeatable `--waive` support to `code-mower decide`,
clarifies `doctor --fleet` hybrid `cloud_app` `version_pin` diagnostics, and
continues modularizing `doctor_fleet.py` (`fleet_gh_api.py`) and
`github_app/reconciler.py` (`github_app/steward.py`). See
[release notes](docs/v370-release-notes.md) and
[qualification contract](docs/v370-qualification.md) for all 7 merges since
v3.6.0.

- **All three v3.6.0 graduated P2 follow-ups resolved (#1624, #1625, #1628):**
  Enforces strict-subset `/api/ingest` and legacy receipt validation in
  `cloud_client/operations.py` and documents 24h provider catalog snapshot
  throttling in `docs/cloud-sharing.md` (closes #1614; #1624); verifies
  shared-head peers, binds coalesced evaluation passes to their own trigger
  delivery IDs, and enforces the lane allowlist and wire-schema validation in
  `github_app/gate_events.py` (closes #1617; #1625); fixes partial-heartbeat
  resolved-repo, failure-to-warning, and casing transitions in
  `fleet_heartbeat.py` plus truncated verdict count/telemetry persistence across
  `worker.py` and `github_app/worker_api.py` (closes #1616; #1628).
- **Governance UX & fleet diagnostics (#1622, #1623):** Adds repeatable
  `--waive` support in a single decision comment for `code-mower decide`
  (`decisions.py`, `tools/decisions.py`; #1622) and clarifies `doctor --fleet`
  `version_pin` diagnostics for hybrid/unpinned `cloud_app` repositories
  (#1623).
- **Modular decomposition & posture sync (#1621, #1623, #1627):** Extracts
  `fleet_gh_api.py` from `doctor_fleet.py` (#1623), extracts steward CI summary
  and auto-merge helpers from `github_app/reconciler.py` into
  `github_app/steward.py` (#1627), and syncs live v3.6.0 deployment posture,
  architecture, and v3.7.0 priorities (#1621).

## 3.6.0 — Cloud Gate Internal Events, `decide --wait`, Telemetry Dedup, Retry Hardening & Decomposition

Code Mower 3.6.0 adds opt-in fail-open Cloud Gate internal evaluation and PR
lifecycle events (`github_app/gate_events.py` -> `codemower.com`
`/api/internal/gate/events`), `code-mower decide --post --wait` governance UX
(`decide_wait.py`), UUIDv5 + 24h local TTL deduplication for
`provider_catalog_snapshot` telemetry, bounded retries for PyPI lookups and
fleet `gh api` calls, resolution of all three v3.5.0 graduated P2 follow-ups
(#1604, #1605, #1606), and modular extractions from `doctor_fleet.py` and
`reconciler.py`. See [release notes](docs/v360-release-notes.md) and
[qualification contract](docs/v360-qualification.md) for all 8 merges since
v3.5.0 (tracks P2 follow-ups #1614, #1616, #1617).

- **Cloud Gate internal evaluation & PR lifecycle events (#1613):** Adds
  opt-in, fail-open, metadata-only `github_app/gate_events.py` emitting
  `code_mower.gateEvent.v1` evaluation and PR lifecycle events to
  `codemower.com` `/api/internal/gate/events` (gated on
  `CODE_MOWER_GATE_S2S_SECRET` + `CODE_MOWER_GATE_EVENTS_ENDPOINT` /
  `CODE_MOWER_CLOUD_ENDPOINT`).
- **Governance UX & telemetry deduplication (#1611, #1619):** Adds `--wait`
  (`--wait-timeout` / `--wait-interval`) to `code-mower decide --post` via
  `decide_wait.py` to wait for `code-mower/gate` on the exact head SHA (#1619);
  deduplicates `provider_catalog_snapshot` events with deterministic UUIDv5 IDs
  and a 24h local TTL throttle (#1611).
- **Retry hardening & v3.5.0 P2 follow-ups (#1610, #1612):** Hardens
  `self_update.py` PyPI lookups and `doctor_fleet.py` `gh api` calls with
  bounded retries (#1610); resolves v3.5.0 graduated P2 follow-ups across
  `decisions.py`, `cloud_telemetry.py`, `worker.py`, and `fleet_heartbeat.py`
  (closes #1604, #1605, #1606; #1612).
- **Modular decomposition & posture sync (#1609, #1615, #1618):** Moves fleet
  upgrade orchestration from `doctor_fleet.py` to `fleet_thin_upgrade.py`
  (#1615), extracts P2 follow-up helpers from `github_app/reconciler.py` to
  `github_app/gate_decisions.py` (#1618), and syncs live v3.5.0 posture,
  architecture, and v3.6.0 roadmap docs (#1609).

## 3.5.0 — Cloud Gate Telemetry, Turnkey Decisions, Upgrade & Worker Resilience, Debouncer Hardening & Decomposition

Code Mower 3.5.0 adds opt-in fail-open Cloud Gate `reviewer_run` telemetry,
turnkey `code-mower decide --pr <N> --resolves <protected_path|pr_size>`
decisions, hardened `self-update --refresh` (`UV_NO_CACHE=1`/retry) and
persistent `worker-state.json` worker identity, shared-workstation Rule 8 and
read-only preflight stale-base warnings, debouncer backpressure and
`fleet_heartbeat.py` recovery fixes, isolated Devin post-review verification,
and modular extractions from `reconciler.py` and `doctor_fleet.py`. See
[release notes](docs/v350-release-notes.md) and
[qualification contract](docs/v350-qualification.md) for all 11 merges since
v3.4.0 (Ref #1596).

- **Cloud Gate telemetry & worker metadata forwarding (#1603):** Adds opt-in,
  fail-open Cloud Gate -> CodeMower.com `reviewer_run` telemetry
  (`github_app/cloud_telemetry.py`, gated on `CODE_MOWER_CLOUD_ENDPOINT` +
  `CODE_MOWER_CLOUD_TOKEN`) with worker verdict metadata forwarding.
- **Upgrade resilience, persistent worker identity & P2 follow-ups (#1599, #1601, #1607):**
  Hardens `self_update.py --refresh` (`UV_NO_CACHE=1`/retry), persists
  `~/.local/state/code-mower/worker-state.json`, and resolves `worker_service.py`
  short-hostname domain collisions (closes #1585, #1607); resolves
  `fleet_heartbeat.py` worker-mode recovery edge cases (closes #1581, #1601);
  hardens `github_app/debounce.py` backpressure retries, pending-key cap, and
  coalesced delivery ack cleanup (closes #1586, #1599).
- **Turnkey decisions, shared-workstation rules & isolation (#1594, #1597, #1598):**
  Adds `code-mower decide --pr <N> --resolves <protected_path|pr_size>` and
  broadens `scripts/render_release.py` doc coverage (#1598); adds
  Shared-Workstation Rule 8 in `agent_sync_rules.py` and
  `integrations/devin-bot/playbook.md` plus read-only stale-base warnings in
  `preflight.py` (#1597); isolates Devin post-review verification from
  disposable checkout git files (#1594).
- **Modular decomposition & release posture (#1593, #1595, #1600, #1602):**
  Extracts `github_app/gate_decisions.py` (#1600) and `fleet_thin_upgrade.py`
  (#1602), requires CodeMower.com point-release parity checks (#1593), and
  aligns README, architecture, Slack posture, and v3.5.0 roadmap docs (#1595).

## 3.4.0 — CI Velocity, 45x CLI Module Import Speedup, Webhook Storm Debounce, Fleet Upgrade Reliability & Modular Decomposition

Code Mower 3.4.0 delivers ~3x faster sharded PR CI, 45x faster cold CLI module
import (`740ms` -> `16ms`), bounded trailing-edge commit-SHA webhook debouncing
and self-echo webhook suppression, hostname-normalized Day-2 fleet upgrades with
compact `doctor --fleet` tables, isolated Devin CLI workspace auditing, and
modular decomposition of monolithic test suites and core modules. See
[release notes](docs/v340-release-notes.md) and
[qualification contract](docs/v340-qualification.md) for all 16 merges since
v3.3.1 (Ref #1574).

- **CI velocity, lazy CLI & test de-monolithing (#1577, #1582, #1583, #1588, #1589, #1590, #1591):**
  Defers 55 eager subcommand imports in `cli.py` (`740ms` -> `16ms`, #1582),
  broadens fail-closed `scripts/classify_ci_scope.py` with honest `cli.py` lazy
  boundary edges (#1577, #1588), shards Python 3.12 unit tests 3-way with LPT
  balancing (#1577, #1583), splits `tests/test_github_app.py` (9.6k LOC)
  and `tests/test_release_hygiene.py` (8.5k LOC) into cohesive modules (#1589,
  #1590), and fixes `test_release_hygiene.py` imports and `self_update`
  monotonic clock forwarding (#1591).
- **Webhook storm resilience & Cloud Gate extraction (#1572, #1579, #1587):**
  Suppresses self-echo gate status and non-terminal CI webhooks (#1572), adds
  bounded trailing-edge commit-SHA webhook debouncing (`github_app/debounce.py`,
  #1579), and extracts stateless models to `github_app/models.py` (#1587).
- **Fleet upgrade reliability, ops UX & isolation (#1575, #1578, #1580, #1584):**
  Normalizes `worker_id` hostname drift and adds `--skip-cloud-gate` `/livez`
  resilience (#1578), adds `--worker-host` parity to `fleet_heartbeat.py` and
  compact summary tables to `doctor --fleet` (#1575), extracts
  `fleet_health_checks.py` (#1584), and isolates Devin CLI audits from PR
  workspace config and operator `$HOME` (#1580).
- **Release automation & P2 follow-ups (#1573, #1576):** Resolves #1557 and
  #1568, enables `--devin` in policy v2 doctor checks, and extends
  `scripts/render_release.py` to active supporting docs.

## 3.3.1 — macOS `gui/<uid>` Antigravity Remote Smoke Probe & CLI/Docs Accuracy Patch

Code Mower 3.3.1 fixes remote macOS SSH `antigravity` worker smoke probes by
executing them inside an isolated, ephemeral `gui/<uid>` LaunchAgent with
fail-closed `launchctl bootout`, replaces remaining obsolete v1/v2 `init` and
`doctor` CLI hints in `next_steps.py` and `migration.py`, aligns `README.md`
and active fleet/CLI docs with `v3.3.x`, and updates `.code-mower/policy.yml`
for `codemower-ai/code-mower` (`docs_only_severities: [P0, P1]`, `effort: auto`,
`p2_round_limit: 4`). See [release notes](docs/v331-release-notes.md) and
[qualification contract](docs/v331-qualification.md) for all 6 merges since
v3.3.0 (Ref #1569).

- **macOS `gui/<uid>` Antigravity remote smoke probe (#1564):** Executes macOS
  SSH `antigravity` smoke probes inside an ephemeral, isolated `gui/<uid>`
  LaunchAgent (`0600` allowlisted env JSON, bounded output reads, guaranteed
  fail-closed `launchctl bootout`) so `code-mower doctor --fleet` verifies
  `codex`, `claude`, and `antigravity` over SSH without `--skip-smoke`.
- **CLI & active-doc accuracy cleanup (#1563, #1565, #1566, #1567):** Replaces
  removed `init --easy` / `--profile` / `--set-transport` hints in
  `src/code_mower/next_steps.py` and `src/code_mower/migration.py` with valid
  v3 commands and regression guards (#1566); aligns `README.md` (`12` core CLI
  commands) and fleet/onboarding docs with `--worker-host`, `900s` Antigravity
  preflight timeouts, and `v3.3.x` (#1563, #1565, #1567).
- **Repository policy velocity tuning (#1570):** Enables
  `docs_only_severities: [P0, P1]`, `effort: auto`, and `p2_round_limit: 4` in
  `.code-mower/policy.yml`.

## 3.3.0 — Preset-Aware P2 Convergence, Unified Fleet `worker_host`, Self-Update Propagation Retry, Probe Trust Hardening, and Automated Active-Doc Rendering

Code Mower 3.3.0 tunes preset-aware `p2_round_limit` defaults with fail-closed
3-round single-lane P2 convergence, unifies `--worker-host` and
`fleet.json:worker_host` across fleet setup and doctor checks, adds bounded
PEP 691 PyPI propagation retry and `--refresh` to `code-mower self-update`,
replaces the 500-PR closed-branch scan cap with targeted per-branch lookups,
extends `scripts/render_release.py` to synchronize active-doc version pins,
hardens legacy `--probe-runtime` and runner CLI auth probes, decomposes
`reconciler.py` and `doctor_fleet.py`, and resolves all 6 `v3.2.0` graduated
P2 follow-ups. See [release notes](docs/v330-release-notes.md) and
[qualification contract](docs/v330-qualification.md) for all 14 merges since
v3.2.0 (Ref #1545).

- **Velocity & P2 convergence (#1548, #1549):** Tunes preset-aware
  `p2_round_limit` defaults (`solo`: `3`, `team`: `4`, `regulated`: `6`), adds
  fail-closed 3-round single-lane P2 convergence when `P0=0, P1=0` and
  independent lanes pass, and defaults Antigravity preflight timeouts to `900s`
  with actionable `--timeout` error hints.
- **Unified Day-2 fleet UX & self-update resilience (#1551, #1554, #1560):**
  Adds `--worker-host` and `fleet.json:worker_host` to `fleet init-config` and
  `doctor --fleet`; adds `--refresh`, `pip --no-cache-dir`, and bounded PyPI
  simple-index propagation retry to `code-mower self-update`; replaces the
  500-PR closed-branch scan cap with targeted per-branch PR lookups.
- **Security & probe trust hardening (#1544, #1556):** Legacy `code-mower.yml`
  `doctor --probe-runtime` and runner CLI auth probes trust only built-in probe
  inputs, allowlisted environment/PATH resolution, and packaged, loopback, or
  `LOCAL_LLM_API_BASE` endpoints without following redirects.
- **Release rendering, decomposition & v3.2.0 P2 follow-ups (#1543, #1546, #1547, #1550, #1553, #1555, #1561):**
  Extends `scripts/render_release.py` to sync active canonical doc version
  pins, extracts `github_app/coordination.py` and `fleet_web_metadata.py`, and
  resolves all 6 `v3.2.0` graduated P2 issues (#1494, #1508, #1520, #1529,
  #1531, #1541).

## 3.2.0 — Threat-Model-Aware Audits, PR Stewarding Loop, Effort-Tiered Routing, and Fleet Upgrades

Code Mower 3.2.0 adds default-branch `docs/SECURITY.md` threat-model injection
and tier scaffolding, opt-in Cloud Gate PR stewarding (rolling CI-failure
comments, fail-closed behind-base branch auto-update, and versioned SQLite
policy-projection caching), effort-tiered audit routing (`low`/`medium`/`high`),
and one-command Day-2 fleet upgrades (`code-mower upgrade --fleet`, closing
#1458). See [release notes](docs/v320-release-notes.md) and
[qualification contract](docs/v320-qualification.md) for all 23 merges since
v3.1.0 (Ref #1485).

- **Threat-model-aware audits (#1484, #1489, #1490):** Auto-injects
  `docs/SECURITY.md` (`<= 8 KB`, strictly from the default branch, never PR
  head) into `codex`, `claude`, `antigravity`, and `preflight` audit prompts
  and scaffolds tier-appropriate threat models in `code-mower init`.
- **PR stewarding & SQLite cache versioning (#1502, #1505, #1516, #1517, #1523, #1528):**
  Versions SQLite auto-read policy cache tags for immediate schema activation
  on upgrade, adds snapshot-driven rolling CI-failure steward comments, and
  wires durable fail-closed behind-base PR branch auto-updates into Cloud Gate.
- **Effort-tiered audit routing (#1500, #1503):** Routes `low`, `medium`, and
  `high` reasoning effort by touched path scope across all peer audit lanes,
  `preflight`, and `worker`.
- **Day-2 fleet upgrades & P2 hardening (#1487, #1488, #1492, #1496, #1506, #1510, #1518, #1526, #1527, #1534, #1537, #1540):**
  Ships `code-mower upgrade --fleet` with CAS-protected worker draining and
  isolated post-upgrade `doctor --fleet` verification (closing #1458), plus
  resolves v3.1.0 graduated P2 follow-ups (#1473, #1474, #1477, #1478).

## 3.1.0 — Rolling PR Comment Findings Mirror, Worker Drain Control Plane, v2-First CLI/Doctor, Docs-Only Policy, and Zero-Drift Contracts

Code Mower 3.1.0 hardens Pure Cloud Gate operations, simplifies the CLI and
`doctor` for `.code-mower/policy.yml`, mirrors sanitized blocked findings into
rolling PR comments for hosted agents without `checks: read`, and adds
zero-drift CI/doc contracts. See [release notes](docs/v310-release-notes.md)
and [qualification contract](docs/v310-qualification.md) for all 11 merges
since v3.0.0 (Ref #1467).

- **Cloud Gate visibility & control-plane worker drain:** Added rolling PR
  comment mirror (`<!-- CODE_MOWER_BLOCKED_FINDINGS:<lane> -->`) for sanitized
  blocked findings when `publication.include_structured_findings: true`,
  auto-updating to `RESOLVED` on `PASS` (#1476); added durable
  `POST /worker/drain`, `POST /worker/resume`, atomic zero-TOCTOU claim checks,
  and `GET /worker/status` drain/in-flight telemetry (#1468).
- **v2-first CLI, `doctor`, and docs-only policy:** Promoted `app` and `worker`
  to core `--help`, enabled native `.code-mower/policy.yml` support in `doctor`
  and `controller`, suppressed legacy v0.5–v1.x `doctor` flags, and removed
  stale `init --easy` hints (#1470); added opt-in
  `blocking.docs_only_severities` with fail-closed `git diff --raw -z`
  enforcement across `worker`, `codex`, `claude`, `antigravity`, and `preflight`
  (#1469).
- **Zero-drift contracts, P2 polish, and security hardening:** Added CI test-ref
  and canonical doc CLI parser contract tests (#1475), reconciled 13 active docs
  and fixed `ci.yml`'s docs-only fast path (#1466), resolved graduated P2 items
  across `app_create`, `doctor_fleet`, and `render_release` (#1471, closing
  #1446 and #1461), enabled repo Cloud Gate squash auto-merge (#1465), and
  hardened size-guardrail override labels (#1480), context-pack symlink writes
  (#1479), and `local_llm` API path percent-encoding (#1481).

## 3.0.0 — Pure Cloud Gate, 1-Click App Setup, Check Run Parity, Auto-Filed P2 Issues, and Legacy v1 Retirement

Code Mower 3.0.0 completes Pure Cloud Gate (`.code-mower/policy.yml` + Hosted
Cloud Gate + `code-mower worker`), retiring legacy v1 Actions workflows and
modules. See [release notes](docs/v300-release-notes.md) and
[qualification contract](docs/v300-qualification.md) for all 20 merges since
v2.3.0 (Ref #1441).

- **Breaking — Pure Cloud Gate & legacy v1 retirement:** Deleted legacy v1
  Actions audit modules, templates, wrappers, and dead tests (-43,166 LOC;
  #1459); retired `POST /policy-sync`, `REPO_POLICIES_JSON`, `sync-cloud`,
  `policy_sync`, and `migration_mirror` (#1448, #1452, #1453); migrated this
  repo to `.code-mower/policy.yml` (`preset: solo`) with 14 legacy workflows
  deleted and path-scoped fast CI wired (#1462).
- **1-click App setup, Check Run parity, and Cloud Gate autonomy:** Added
  `code-mower app create` and first-time `worker pair` bootstrap (#1442); Check
  Run waiver/P2 parity, sanitized fix hints, and `solo`/`team` structured
  findings defaults (#1444); native `.code-mower/policy.yml` in `preflight` and
  `doctor --fleet` hybrid detection (#1445); behind-main ancestor base-SHA and
  base-tip policy reads in `worker` (#1456); solo-founder org `preset: solo`
  overrides (#1457); and auto-filed P2 follow-up issues (#1454).
- **Release hygiene, fast CI, and test decoupling:** Added active-doc version
  drift guard and worker control-plane status check (#1460), CI scope
  `--all-outputs`/`--exclude-prefix` (#1455), `release_metadata` release test
  parameterization (#1463), legacy-file test decoupling (#1447, #1449, #1451),
  parallel test speedups (#1450), and v2.3.0 doc alignment (#1439, #1440).

## 2.3.0 — Multi-Installation Cloud Gate, Auto-Read `.code-mower/policy.yml`, Per-Lease Worker Clone Tokens, Opt-In Squash Auto-Merge, `worker pair`, Blocked Check Run Findings, and Conditional P2 CI Discovery

Code Mower 2.3.0 completes zero-friction Hosted Cloud Gate and worker
onboarding with multi-installation GitHub App support, automatic
`.code-mower/policy.yml` reading with SQLite caching and push-webhook
invalidation (retiring `POST /policy-sync`), short-lived per-lease read-only
worker clone tokens, opt-in Cloud Gate squash auto-merge for non-protected PRs,
`code-mower worker pair` handshakes, and sanitized structured findings in
blocked `code-mower/audit/<lane>` Check Runs. It also adds conditional
multi-workflow CI discovery for the P2 cap (#1284), zero-workflow Cloud Gate
recognition in `doctor --fleet`, headless macOS LaunchAgent and `UV_NO_CACHE`
hygiene, transient comment-pagination drift retry in gate evaluation, and CI
hardening across docs-only fast paths, Playwright setup, and offline
`calibration bench` verification. The [release notes](docs/v230-release-notes.md)
and [qualification contract](docs/v230-qualification.md) cover all 17 merges
since v2.2.0 (Ref #1420).

- **Multi-installation Cloud Gate, auto-read `.code-mower/policy.yml`, and opt-in squash auto-merge.**
  Added multi-installation GitHub App support in Hosted Cloud Gate with
  per-installation token, halt, and rate-limit isolation, App-JWT repository
  installation discovery, webhook installation learning and validation, and
  optional `--installation-id` / `--installation-ids` (#1429). Added automatic
  `.code-mower/policy.yml` reading via the GitHub App API with SQLite caching,
  default-branch push-webhook invalidation, and explicit opt-in
  `contents: read` on `active_pr_ops` (#1433). Added the opt-in `auto_merge`
  schema to `.code-mower/policy.yml` and Cloud Gate policy projections (default
  off, squash-only, fail-closed) alongside multi-installation
  `CODE_MOWER_GITHUB_APP_INSTALLATION_IDS` checks in `doctor --container`
  (#1434). Wired `--allow-worker-clone-tokens` /
  `CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS` into the Cloud Gate CLI,
  surfaced `/readyz` capability flags, and retired `POST /policy-sync` /
  `CODE_MOWER_POLICY_SYNC_TOKEN` with scoped migration cleanup (#1435).
  Implemented opt-in Cloud Gate squash auto-merge for non-protected PRs using a
  single-repo uncached token (`contents: write`, `pull_requests: write`,
  `metadata: read`), strict fail-closed protected-path and review/drift checks,
  unconditional no-retry on merge PUT, and `CODE_MOWER_BUILDER:<vendor>`
  trailer preservation (#1436).
- **Zero-PAT worker clone tokens, `worker pair` handshake, blocked Check Run findings, and headless macOS hygiene.**
  Minted short-lived per-lease read-only clone tokens inside
  `POST /worker/claim` and consumed them directly in worker Git authentication
  with full absolute deadline enforcement across DNS, TCP connect, TLS
  handshake, HTTP headers/body, and JWT signing (#1432). Added
  `code-mower worker pair` for control-plane handshakes with optional Railway
  token sync, LaunchAgent ownership/collision guards, and smoke verification
  (#1430). Rendered sanitized structured Markdown findings (`finding_id`,
  severity, file, line, title/fix hint) and line annotations into blocked
  `code-mower/audit/<lane>` GitHub Check Runs (`output.text` +
  `output.annotations`), gated strictly on default-branch
  `publication.include_structured_findings` (#1424), and added opt-in
  `publication.include_structured_findings` support to `.code-mower/policy.yml`
  compiled into v1-compatible config for worker Check Run findings rendering
  (#1437). Added headless macOS
  LaunchAgent fallback (`LimitLoadToSessionType: ["Aqua", "Background"]` and
  `gui/<uid>` -> `user/<uid>`) in `worker_service.py` plus `UV_NO_CACHE=1` and
  `--pip-args=--no-cache-dir` hygiene in `self_update.py` (#1423).
- **Gate reliability, conditional multi-workflow P2 cap, and zero-workflow fleet diagnostics.**
  Carried conditional (`paths:`/`paths-ignore:`/`branches:`/`branches-ignore:`)
  `pull_request` CI workflow descriptors into P2 cap evaluation with
  fail-closed handling for incomplete discovery, incompatible runtimes, or
  truncated/invalid PR file lists (#1427, closing #1284). Recognized pure
  zero-workflow `.code-mower/policy.yml` Cloud Gate repositories in
  `doctor --fleet` and `fleet upgrade` while failing closed on malformed or
  symlinked policies and hybrid repos with legacy workflows or pins (#1425).
  Auto-retried once on transient GitHub comment-pagination drift during gate
  evaluation (#1426).
- **CI hardening and documentation alignment.**
  Added a fail-closed docs-only pull request CI fast-path (#1408), hardened
  Playwright Chromium installation in Board qualification and wired automated
  `calibration bench` CI and wheel rehearsal verification (#1428), and synced
  core and supporting operational guides with the v2.2.0 baseline (#1422,
  #1421).

## 2.2.0 — Single `code-mower worker` Daemon, Durable SQLite Queue & DB Policy Store, Continuous Calibration Gate, Built-In ROI Telemetry, and v1 Retirement Prep

Code Mower 2.2.0 introduces the single-process `code-mower worker` daemon and
durable SQLite worker queue / DB policy store on the Hosted Cloud Gate, ships
continuous calibration gating (`code-mower calibration bench`) and built-in ROI
telemetry (`code-mower stats --repo`), archives pre-v2 planning docs with v1
`init` deprecation guidance, and closes post-v2.1.0 DX carry-overs. The
[release notes](docs/v220-release-notes.md) and
[qualification contract](docs/v220-qualification.md) cover all 12 merges since
v2.1.0 (Ref #1386).

- **Single `code-mower worker` daemon and lifecycle CLI.**
  Added an outbound HTTPS long-poll audit worker executor (`worker.py`) with
  `--concurrency`, local bare-mirror + ephemeral worktree checkouts, isolated
  `HOME`/`TMPDIR` reviewer execution, 30s heartbeats with immediate stale-SHA
  process-group cancellation, private-repo Git auth, and HMAC-signed
  `/audit-verdicts` reporting (#1414). Added `worker_service.py` and the
  `code-mower worker` lifecycle CLI (`init`, `run`, `smoke`, `self-update`,
  `service install|status|restart|remove` for a single macOS LaunchAgent +
  mode-`0600` `~/.config/code-mower/worker.env`), plus `doctor --fleet` worker
  health checks (`fleet.worker_online`, `fleet.worker_version`,
  `fleet.worker_smoke`; #1417). Fixed `/worker/heartbeat` wire-protocol
  compatibility between `worker.py` and `worker_api.py`, waited for
  `launchctl bootout` unload before `bootstrap`, populated
  Homebrew/`~/.local/bin` `PATH` in LaunchAgent plists, defaulted worker lanes
  to `("codex", "claude")`, and gated ambient `HOME` exposure for Antigravity
  behind explicit `CODE_MOWER_ALLOW_AMBIENT_ANTIGRAVITY_HOME=1` opt-in (#1419).
- **Railway durable SQLite job queue, worker HTTP API, and DB policy store.**
  Added stdlib SQLite `GateStateStore` (`github_app/state_store.py`) for
  durable audit job queuing (lease tokens/TTL, stale-SHA supersession, 1x
  `infra_error` retry), worker heartbeats, and persistent per-repo policy
  projections (#1412). Wired `github_app/worker_api.py` into the Hosted Cloud
  Gate HTTP server (`POST /worker/claim`, `POST /worker/heartbeat`,
  `GET /worker/status`, `POST /policy-sync`, lease-validated
  `POST /audit-verdicts`, anonymized `/readyz` `worker_pool`), live
  `Reconciler` queue dispatch and DB policy overlay, signed
  `code-mower policy sync-cloud --apply --cloud-gate-url`, and non-root `/data`
  volume support in `docker/gate.Dockerfile` (#1415).
- **Continuous calibration gate and built-in ROI telemetry.**
  Added `code-mower calibration bench` with live reviewer CLI/model provenance
  version-bump detection, atomic baseline persistence, and strict `--gate`
  exit-code enforcement (#1410). Added `code-mower stats --repo` (`stats.py`)
  computing median open-to-merge latency, Round-1 pass rate, confirmed P0/P1
  defects caught per kLOC, and 14-day post-merge revert/hotfix rate from
  attested PR history (#1413).
- **v1 retirement prep, pre-v2 docs archive, and post-v2.1.0 fixes.**
  Archived pre-v2 historical planning/audit docs cleanly under `docs/archive/`
  and added v2.2.0 deprecation guidance on `--legacy-v1` `init` scaffolding
  (#1416). Defaulted `code-mower init --preset` to v2 zero-workflow
  `.code-mower/policy.yml` with explicit `--thin` opt-in and wired
  `antigravity_cli` lane config (`github-actions[bot]`,
  `decision_coverage=True`) plus opt-in `trigger_policy` / `enabled_by_default`
  support in Actions-mode gate templates (#1405, #1411). Rejected
  `audit_publication.prepare_review` for unconfigured local lanes (#1404,
  #1407), exempted `gate.publisher=cloud_app` from workflow-based
  `provider.review_hygiene` checks while failing closed on competing Actions
  gate publishers (#1403), fixed stale covered entries in `fleet_heartbeat.py`
  (#1398), preserved `--no-cache-dir` during `pipx` `self-update` (#1409), and
  aligned canonical guides with the published v2.1.0 baseline (#1406).

## 2.1.0 — Live Lever-3 Hosted Cloud Gate (`active_pr_ops`), Hybrid Zero-Workflow Migration, Calibrated Antigravity 3rd Merge-Authority Peer Lane, and v2-by-Default Onboarding

Code Mower 2.1.0 activates the Hosted Cloud Gate `active_pr_ops` hybrid
zero-workflow migration path, calibrates cross-vendor reviewer recall parity to
promote `antigravity_cli` as an opt-in 3rd merge-authority peer lane, and
defaults `code-mower init` to `.code-mower/policy.yml`. The
[release notes](docs/v210-release-notes.md) and
[qualification contract](docs/v210-qualification.md) cover all 15 merges since
v2.0.0 (Ref #1384).

- **Live Lever-3 Hosted Cloud Gate (`active_pr_ops`) and hybrid zero-workflow migration.**
  `PROFILE_ACTIVE_PR_OPS` requires `pull_requests: write` alongside
  `issues: write` while keeping `contents`, `workflows`, and `administration`
  forbidden and merge authority disabled (#1400). `doctor --fleet` adds GitHub
  App permission checks (`fleet.cloud_gate.app_permissions`), 30-day
  `CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT` pre-expiry checks
  (`fleet.claude_oauth_expiry`), and linear-time JS release-facts export
  parsing (#1329, #1388). `code-mower upgrade --to-zero-workflow --keep-local-cli-audits`
  retires obsolete GitHub-hosted control-plane workflows while retaining
  `local-cli-audit.yml`, `local-audit-request.yml`, and
  `local-audit-publication.yml` (#1397).
- **Reviewer-recall parity and calibrated Antigravity 3rd merge-authority lane.**
  Expanded the seeded-defect benchmark corpus to 51 cases (`35` P0/P1
  regressions, `1` P2, `15` clean controls) with exact `Fraction`-based
  `calibration_parity_passed()` (#1387, #1392). Calibrated the base audit
  rubric, Codex anti-ratchet guidance, Claude `--effort high` multi-file
  checklist, and Antigravity diff-context handling (#1396). Wired attested
  local-CLI execution, default-branch publication, and Cloud Gate extraction
  for `antigravity_cli` (#1399) and promoted `antigravity_cli` to calibrated
  opt-in `merge_authority: true` (`"antigravity-reviewer-v210"`, fail-closed
  `provider_capabilities.normalize_lane`, `review_hygiene`, and `pr_ops`
  dispatch; #1401).
- **v2-by-default onboarding, cloud policy sync, and fleet operations.**
  Defaulted bare `code-mower init` to `.code-mower/policy.yml` (`--legacy-v1`
  fallback; #1393). Added `code-mower policy sync-cloud` and full v2
  `pr_ops_config` / `builder_identity` projection parity (#1390),
  `code-mower runners sync-env [--host]` (#1389), bounded 1x transient infra
  retry (`CODE_MOWER_AUDIT_INFRA_RETRIES`; #1391), daily transition-only
  `code-mower fleet heartbeat` (#1394), automatic standalone pin and
  `builder:antigravity` sync in `fleet upgrade` and `upgrade` (#1395), and
  published v2.0.0 baseline docs (#1385).

## 2.0.0 — Zero-Workflow Control Plane, Open Merge-Bar Policy Spec v2, Zero-Guesswork Onboarding, Slimmed CLI, Calibration-Earned Auto-Approve, and Mechanical PR-Size Guardrails

Code Mower 2.0.0 adds a zero-workflow path for repositories that use the
Hosted GitHub App. The [release notes](docs/v200-release-notes.md) and
[qualification contract](docs/v200-qualification.md) cover all 34 merges
since v1.17.0 (Ref #1160).

- **P0 Zero-Workflow Control Plane.** The opt-in `active_pr_ops` profile adds
  bounded client writes, webhook metadata and CLI controls. `/audit-verdicts`
  verifies results, and `IdempotentAuditDispatcher` deduplicates audit requests.
  The App coordinates owner notifications and fix rounds, reads v2 policy and
  reports advisory auto-approval eligibility. Actions users get one
  `local-audit-publication` job with step receipts (#1351, #1365, #1366,
  #1374, #1375, #1376).
- **Open Merge-Bar Policy Spec v2.** `policy_spec.py` validates six controls
  in `.code-mower/policy.yml`. `doctor` discovers the policy and checks for
  obsolete workflows. The Lever-3 Actions cost check, read-only MCP
  `policy_summary` tool and [onboarding guide](docs/v2-zero-workflow-onboarding.md)
  help operators inspect the setup (#1352, #1367, #1369, #1370, #1371).
- **Onboarding.** `onboarding_v2.py` powers `init --v2` and `--preset`.
  `upgrade --to-zero-workflow` previews removals. Consumer setups stop copying
  `decisions.py` and `p2_*.py`. Use two-stage `doctor --fix-branch-protection`
  and `code-mower smoke` to verify red, fixed and green states (#1356, #1357,
  #1361, #1364, #1372).
- **CLI.** Default help lists 11 core commands. `--help-all` groups the full
  command set, and a plugin registry loads optional integrations on demand
  (#1360, #1362).
- **Calibration.** `auto_approve.py` evaluates an opt-in policy that defaults
  to off. `shadow_graduation.py` and `calibration shadow-graduation` assess
  Antigravity evidence. Isolated audits preserve the macOS Keychain `HOME`
  fallback, and shadow runs distinguish auth failures, timeouts and other
  exits (#1354, #1358, #1359, #1363, #1368, #1371).
- **Fail-closed PR-size guardrails in preflight, local pre-push hooks, and hosted code-mower/gate.**
  Preflight warns above 75% of the line budget and stops oversized reviews
  unless `--allow-oversized-pr` is explicit.
  `agent install-hooks` adds a pre-push check. The hosted `code-mower/gate`
  enforces configured `max_pr_lines` and `max_pr_files` before dispatching
  audits (#1378, #1379).
- **Sprint 0 and rollout.** Waiver previews bind to the head SHA and finding
  IDs include fingerprints. Managed-template reviews gain rollout criteria
  and blind reviewers run in isolation. Fleet checks handle HTTP 422 on
  organization secrets and adjust the orphan-scan timeout. Runner upgrades
  use `--no-cache-dir` and `runners smoke` defaults to 60 seconds. The
  zero-PAT labeler uses `pull-requests: write` and scopes `GH_TOKEN` to the
  apply step. The project adopted the labeler and recorded the v1.17.0
  baseline (#1345, #1346, #1347, #1348, #1349, #1350, #1355, #1373, #1377).

## 1.17.0 — Hosted Cloud Gate fleet hardening, calibration tuning & anti-ratchet convergence, zero-PAT labeler & runner isolation, operator CLI shortcuts, read-first MCP server, and Fleet DX

Code Mower 1.17.0 hardens Hosted Cloud Gate with non-passing housekeeping run
priority, `local-audit-request` parity, and zero-content-read repository policy
projections (`CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON` and
`export_repo_policy_projection`); adds zero-PAT GitHub App installation token
fallback in `code-mower-agent-pr-labeler.yml.j2` plus fail-closed ephemeral
`HOME`/`TMPDIR` isolation (preserving macOS Keychain lookup and setting
`CLAUDE_CODE_SAFE_MODE=1` for Claude); tunes Codex P2-vs-P3 and Claude
recall-floor rubrics, adds Round-2 ratchet-churn detection in `preflight` and
delta audits, and extracts real `reviewer_usd` and token usage into 4-bucket
replay cost summaries; introduces `code-mower policy show`,
`code-mower gate explain`, and 1-command SHA-bound `code-mower decide`
shortcuts; expands the read-only MCP server with `audit_verdict_get`, `gate`,
`calibration_report`, and `doctor` (strictly excluding mutations); and adds
`doctor --fleet` credential readiness, `--fix-orphans`,
`code-mower fleet init-config`, and `code-mower fleet upgrade` on top of
v1.16.0. See the [release notes](docs/v1170-release-notes.md) and the
[qualification contract](docs/v1170-qualification.md).

- Prioritize non-passing housekeeping check runs in Hosted Cloud Gate lookup
  windows (`src/code_mower/github_app/reconciler.py`) and add
  `local-audit-request` housekeeping parity plus zero-content-read structured
  policy projections (`CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON`,
  `export_repo_policy_projection`) in `src/code_mower/github_app/policy_parity.py`
  and `reconciler.py` (#1330, #1335, Ref #1332).
- Add zero-PAT GitHub App installation token fallback and REST
  `issues/{n}/labels` mutations in `code-mower-agent-pr-labeler.yml.j2` with
  YAML AST upgrade handling (`_has_flow_token_binding`) in
  `src/code_mower/upgrade.py` (#1339, Ref #1332).
- Isolate Antigravity, Gemini, and Claude audit runners in fail-closed
  ephemeral clean `HOME`/`TMPDIR` directories with allowlisted read-only
  credentials (`provider_runners/process.py`, `antigravity_cli_audit_pr.py`,
  `gemini_cli_audit_pr.py`, `claude_audit_pr.py`, `claude_cli_environment.py`),
  preserving macOS Keychain `HOME` lookup and setting `CLAUDE_CODE_SAFE_MODE=1`
  for Claude (#1336, #1343, Ref #1332).
- Tune Codex P2-vs-P3 and Claude recall-floor review rubrics while preserving
  trusted decision exceptions (`codex_audit_pr.py`, `claude_audit_pr.py`,
  `templates/lane_prompts/base-audit.md`), add Round-2 ratchet-churn detection
  and simplification nudges in `preflight.py`, `delta_audit.py`, and
  `delta_prompt.py`, and scope diff-only `INSUFFICIENT_CONTEXT:` prompts to
  Antigravity in replay benchmarks while extracting real `reviewer_usd` and
  token usage into 4-bucket cost summaries (`replay.py`, `reviewer_spend.py`,
  `calibration_benchmark.py`, `calibration_suite.py`) (#1334, #1340, #1337,
  Ref #1332).
- Add the 6 Control Knobs view (`code-mower policy show`), compact PR Verdict
  Receipt (`code-mower gate explain`), and 1-command SHA-bound owner shortcuts
  (`code-mower decide --pr <N> --approve-protected-path` and
  `--waive <finding_id> --post`, or with explicit `--head-sha <sha>` for
  offline rendering) in `policy_profiles.py`, `decisions.py`, and `cli.py`
  (#1341, Ref #1332).
- Expand the read-only MCP server (`src/code_mower/mcp_server.py`) with
  `audit_verdict_get`, `gate`, `calibration_report`, and `doctor` while keeping
  `decide` and mutating operations strictly excluded with `-32601` (#1342,
  Ref #1332).
- Add `doctor --fleet` credential readiness checks, `--fix-orphans` alias,
  `code-mower fleet init-config`, and `code-mower fleet upgrade` in
  `src/code_mower/doctor_fleet.py` and `src/code_mower/cli.py` (#1338,
  Ref #1332).
- Record published `v1.16.0` baseline and `v1.17.0` Epic `#1332` roadmap
  documentation (#1333).

## 1.16.0 — 2-stage branch protection bootstrap, gate & P2 hardening, Hosted Cloud Gate parity & async webhook ack, and Fleet/CLI DX

Code Mower 1.16.0 adds core 2-stage branch protection bootstrap and fleet
branch-protection visibility (`branch_protection:` schema in `code-mower.yml`,
`code-mower doctor --fix-branch-protection --branch-protection-stage auto|ci|gate --dry-run`,
and `fleet.repo.<repo>.branch_protection`), hardens gate and P2 edge cases
(source-run base-change cutoff, replacement audit control-comment preservation,
live base force-push P2 check-in scopes, and 64KB shellcheck compliance), fixes
Hosted Cloud Gate shadow parity blockers while decoupling webhook
reconciliation into a bounded async queue (`HTTP 202`) with structured NDJSON
logging, and ships Fleet/CLI DX fixes (`code-mower runners add` sibling env
sync, non-interactive SSH `PATH` fallback, `pipx_metadata.json` `self-update`
backend preservation, and `doctor --fleet` fail-closed JS release-facts parsing
and bounded orphan-branch scans) on top of v1.15.0. See the
[release notes](docs/v1160-release-notes.md) and the
[qualification contract](docs/v1160-qualification.md).

- Add optional `branch_protection:` schema in `src/code_mower/config.py`,
  extend `code-mower doctor --fix-branch-protection` with
  `--branch-protection-stage auto|ci|gate` and `--dry-run` in
  `src/code_mower/doctor_checks/github_branch.py`, and surface
  `fleet.repo.<repo>.branch_protection` visibility in `doctor --fleet` across
  classic protection and repository rulesets (#1326, Closes #1322, Ref #1323).
- Harden source-run base-change cutoff, replacement audit control-comment
  preservation, live base force-push P2 check-in scopes, and keep gate workflow
  shell steps under actionlint/shellcheck's 64KB pipe limit across
  `audit_labeler_lib.py`, `p2_gate_bridge.py`, and gate workflow templates
  (#1328, Closes #1321, Ref #1323).
- Fix Hosted Cloud Gate shadow parity blockers (thin reusable caller regex,
  `pull_request_target` empty `pull_requests: []` verification, personal
  solo-owner parity) and decouple webhook reconciliation into a bounded async
  queue (`HTTP 202`) with structured NDJSON logging in
  `src/code_mower/github_app/dispatcher.py`, `reconciler.py`,
  `policy_parity.py`, `auth.py`, and `cli.py` (#1327, Ref #1323).
- Ship Fleet and CLI DX improvements: `code-mower runners add` shared sibling
  env sync and non-interactive SSH `PATH` fallback (`runners.py`), benign
  `pipx_metadata.json` handling and `--backend` preservation in
  `code-mower self-update` (`self_update.py`), and fail-closed
  `src/lib/release-facts.generated.js` parsing plus bounded closed-PR orphan
  branch scans in `code-mower doctor --fleet` (`doctor_fleet.py`) (#1325,
  Ref #1323).
- Record published `v1.15.0` baseline and `v1.16.0` Epic `#1323` roadmap
  documentation (#1324).

## 1.15.0 — Hosted Cloud Gate full policy & PR-ops parity, `self-update --sync-rules --runners-host`, `doctor --fleet`, opt-in `ubuntu-latest` cloud audit lane, `#1178` calibration suite, and Wave 0 hardening

Code Mower 1.15.0 brings Hosted Cloud Gate to full policy and PR-ops parity
(`github_app/policy_parity.py`, `github_app/pr_ops_parity.py`, opt-in ADR-1096
v2 `active_pr_ops` profile with bounded `issues: write`, `CODE_MOWER_DECISION`
waivers, `p2_round_limit` graduation and Round-6 protected-path check-in, and
`agent-pr-labeler` check classification), chains `code-mower self-update
--sync-rules --runners-host` for one-command fleet upgrades, introduces
`code-mower doctor --fleet` deterministic fleet consistency auditing, adds an
opt-in GitHub-hosted `ubuntu-latest` cloud audit lane, ships the `#1178`
cross-vendor calibration and orthogonality benchmark suite (`code-mower replay
--benchmark`), and lands Wave 0 papercut fixes across `agent_setup.py`,
`agent_sync_rules.py`, `p2_gate_bridge.py`, `builder_lineage.py`, `p2_cap.py`,
`upgrade.py`, gate workflows, and `actions/create-github-app-token` v3.4.0 on
top of v1.14.0. See the [release notes](docs/v1150-release-notes.md) and the
[qualification contract](docs/v1150-qualification.md).

- Add `src/code_mower/github_app/policy_parity.py` (`CODE_MOWER_DECISION`
  JSON/KV waivers, `p2_round_limit` graduation & Round-6 protected-path
  check-in, default-branch `code-mower.yml` /
  `CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON` policy loading, and
  `agent-pr-labeler` internal check classification; #1312, #1319) and
  `src/code_mower/github_app/pr_ops_parity.py` + opt-in ADR-1096 v2
  `active_pr_ops` profile (`issues: write`, zero `contents`/merge authority)
  in `github_app/profiles.py` (#1314, Ref #1159).
- Chain `code-mower self-update --sync-rules --runners-host` across local CLI,
  local AI client rules, and remote SSH runner fleets with unified `--dry-run`
  / `--json` / `--check` and shared sibling venv locking (#1311, Ref #1159).
- Add `src/code_mower/doctor_fleet.py` and `code-mower doctor --fleet` to
  audit fleet version pins, repo variables, retired vars, orphan branches
  (with opt-in CAS `--prune-merged-branches`), local AI client rules, remote
  runners, and Hosted Cloud Gate `/livez` + `/readyz` (#1313, Ref #1159).
- Add opt-in GitHub-hosted `ubuntu-latest` cloud audit lane
  (`templates/workflows/cloud-audit-ubuntu.yml.j2`, `cloud_audit_lane.py`,
  `init --cloud-audit-ubuntu`; #1317, Ref #1159).
- Add `src/code_mower/calibration_suite.py` and `code-mower replay --benchmark`
  with 6 canonical defect classes + 2 clean controls, honest 4-bucket cost
  coverage, and model/harness drift invalidation (#1315, Closes #1178, Ref #1159).
- Land Wave 0 hardening: Antigravity live session env detection, Rule 7,
  multi-agent & auto-merge rules, and immutable 5-line hosted UI pointer
  (#1308, Closes #1299); `code-mower/gate-shadow` exclusion from P2 CI check,
  pending-CI round-limit state, live-ref check-in guards, and unified Grok
  lineage aliases (#1309, Closes #1300); `--to-thin-reusable` shell/schema/mirror
  hardening and `p2_cap.py` same-file churn tracking (#1310, Closes #1305);
  base-branch `edited` stale-gate invalidation, `bot_checkin_hold` guard,
  actionable unlabeled auto-merge status, and `grok-build` aliases (#1316,
  Closes #1301); and atomic `actions/create-github-app-token` `v2.2.2 -> v3.4.0`
  with `NODE_USE_ENV_PROXY: "1"` (#1318, Supersedes #1289).

## 1.14.0 — Unified thin reusable PR ops, `--to-thin-reusable` fleet migration, `agent sync-rules`, unified Cursor/Grok Build vendor family, Cloud Gate single-writer modes, P2 cap hardening, and bounded-snapshot delta audits

Code Mower 1.14.0 (intentionally skipping `v1.13`) adds unified reusable PR
operations (`pr_ops.py`, `.github/workflows/code-mower-pr-ops-reusable.yml`,
and a 22-line caller) with `code-mower upgrade --to-thin-reusable` for thin
reusable workflow migration, introduces `code-mower agent sync-rules`
for local and hosted builder rules, unifies the Cursor -> Grok Build vendor
family in `vendor_families.py` and `github_app/reconciler.py`, hardens Hosted
Cloud Gate `/livez` boot resilience, per-repo `shadow`/`active` single-writer
modes, `gate.publisher` deferral, `decisions.extract_audit_findings()` JSON
waiver parsing, and `doctor` dual-writer detection, hardens P2 cap CI
discovery, serialized graduation, and `audit.protected_paths` Round-6 owner
check-in, enables Claude bounded-snapshot delta mode and Antigravity
`--effort` / `--delta-context-file` hooks, adds the non-blocking Mac Studio
Antigravity shadow audit workflow, curates CLI front-door commands and prunes
4 dead workflow templates, and makes `AGENTS.md` and `CONTRIBUTING.md`
vendor-agnostic on top of v1.12.0. See the
[release notes](docs/v1140-release-notes.md) and the
[qualification contract](docs/v1140-qualification.md).

- Add `src/code_mower/pr_ops.py`, `.github/workflows/code-mower-pr-ops-reusable.yml`,
  and `src/code_mower/templates/workflows/code-mower-pr-ops-caller.yml.j2`
  (22-line caller; #1297, supersedes #1283, #1270) and add
  `code-mower upgrade --to-thin-reusable` (`--reusable-ref`, `--apply`) in
  `src/code_mower/upgrade.py` to write `code-mower-gate.yml` +
  `code-mower-pr-ops.yml`, remove unmodified superseded dispatchers
  (`code-mower-agent-pr-labeler.yml` and `local-audit-request.yml` when not
  needed for non-merge-authority advisory `local_cli` lanes, plus
  `local-cli-audit.yml` and `local-audit-publication.yml` on zero-`local_cli`
  repos) and unreferenced verified `tools/` mirrors, retain workflows handling
  other automated events and custom repo workflows, and enforce the `v1.14.0+`
  SemVer / 40-hex SHA ref floor, full `workflow_call` input/secret/permission
  contract checks, unmodified baseline verification, `tools/` reference
  scanning, and fail-closed dispatcher/profile overlap guards (#1304, Ref
  #1288; follow-up #1305 for `v1.15.0`).
- Add `code-mower agent sync-rules` (`src/code_mower/agent_sync_rules.py`)
  with `~/.grok/` support, headless audit-runner safety guard, and Grok Bot
  guardrails (#1296, Closes #1290).
- Add `src/code_mower/vendor_families.py` to unify Cursor -> Grok Build author
  exclusion across `audit_labeler_lib.py`, `builder_lineage.py`,
  `clear_stale.py`, `init.py`, `preflight.py`, `provider_registry.py`,
  `adapters/cursor_bugbot.py`, and `github_app/reconciler.py`, add `@Build`
  mentions, and refresh `docs/builders-grok-cursor.md`,
  `docs/provider-matrix.md`, and `docs/quickstart.md` (#1294, #1303, Closes
  #1247, #1291).
- Harden Hosted Cloud Gate with `/livez` boot resilience, per-repo
  `shadow`/`active` single-writer modes, `code-mower/gate-shadow`, housekeeping
  check filtering, and `gate:override` parity (#1293), and add
  `decisions.extract_audit_findings()` JSON waiver parsing, `gate.publisher`
  deferral, and a `doctor` dual-writer check (#1303, Ref #1288).
- Harden `p2_cap.py` and `p2_gate_bridge.py` CI discovery and finding
  relocation, deduplicate/serialize graduation in `p2_graduation.py`, wire
  `checks: read` on thin callers, and add `audit.protected_paths` with
  Round-6 owner check-in (#1295, Ref #1288, #1284).
- Enable Claude sanitized read-only snapshot delta rounds in
  `claude_audit_pr.py` / `delta_prompt.py` and add Antigravity `--effort` /
  `--delta-context-file` hooks in `antigravity_cli_audit_pr.py` /
  `preflight.py` (#1298).
- Add the non-blocking Antigravity (`gemini-4-neon-high`) shadow audit
  workflow on Mac Studio (`.github/workflows/antigravity-shadow-audit.yml`,
  `tools/antigravity_shadow_helper.py`, `tools/run_antigravity_audit_pr.sh`)
  with clean-HOME ambient checks, token-isolated probes, and `scripts/dev-python`
  execution on macOS runners (#1285, #1287).
- Curate `FIRST_USER_COMMANDS` (12 daily commands) in `cli.py`, remove 4 dead
  workflow templates (`-407` net LOC; #1292), and make `AGENTS.md` and
  `CONTRIBUTING.md` vendor-agnostic across all builders (#1302).

## 1.12.0 — Antigravity agy 1.5.30 runner and preflight/replay lane, delta-context workflow wiring, clear-stale bot-author diagnostics, workflow hardening, and P2 gate hardening

Code Mower 1.12.0 upgrades the Antigravity CLI audit runner to `agy 1.5.30`
with Google-family model pinning and provenance alignment, adds the opt-in
Antigravity lane to local `preflight` and multi-lane / pairwise `replay` with
Git 2.41+ `--attr-source` diff isolation, wires opt-in
`CODE_MOWER_DELTA_CONTEXT` and live structured delta findings, adds loud
`*_BOT_AUTHORS` `::warning::` annotations and automatic human-owner upgrade
checks, hardens `prepare`-stage matrix filtering, `opened` `clear-stale`
triggers, `agent-pr-labeler`, `code-mower-thin.yml.j2` + reusable gate
`checks: read`, and custom clear-stale lane/dispatch contracts, and hardens
`p2_gate_bridge.py` (`@<ref>` matching and explicit `ci_workflows: []` zero-CI
repo P2 graduation) and `p2_cap.py` on top of v1.11.2. See the
[release notes](docs/v1120-release-notes.md) and the
[qualification contract](docs/v1120-qualification.md).

- Upgrade `src/code_mower/antigravity_cli_audit_pr.py` to `agy 1.5.30`
  read-only `--sandbox --mode plan --output-format json --json-schema` mode
  with explicit `unsandboxed(*)` session denial, Google-family (`gemini-*`)
  model pinning (`gemini-4-neon-high` default), `CODE_MOWER_ANTIGRAVITY_MODEL`
  / `ANTIGRAVITY_MODEL` provenance alignment across `provider_registry.py`,
  `templates/providers.yml`, `templates/code-mower.example.yml`, and
  `campaign_adapters.py`, `Decimal`-safe schema validation, blocked-finding
  invariant enforcement, full-diff UTF-8 byte-offset citation checks, and
  legacy Gemini validator preservation (#1272).
- Add opt-in Antigravity lane support to `src/code_mower/preflight.py` and
  multi-lane / pairwise cross-vendor comparison metrics in
  `src/code_mower/replay.py` with bare `GIT_DIR` Git 2.41+ `--attr-source`
  diff isolation, partial-clone blob hydration, exact blob line coverage for
  renames/copies/mode changes, and diff-verified citation matching (#1277).
- Forward `vars.CODE_MOWER_DELTA_CONTEXT` via `CODE_MOWER_DELTA_CONTEXT_VAR`
  in `.github/workflows/local-cli-audit.yml` and
  `src/code_mower/templates/workflows/self-hosted-local-audit.yml.j2` without
  clobbering runner-level env settings when the repo variable is unset, record
  the `v1.11.2` reverse baseline in `upgrade_workflow_baselines.json` (#1276),
  and enable `publication.include_structured_findings: true` in
  `code-mower.yml` for live delta review envelopes (#1278).
- Emit loud `*_BOT_AUTHORS` `::warning::` annotations and
  `human_author_in_bot_authors: true` in `clear_stale.py`, run automatic
  best-effort `check_trusted_bot_authors_human_owner` checks during standard
  and `--pin-only` `code-mower upgrade`, and restrict `"lane"` in
  `repository_dispatch` `client_payload` to `code-mower-local-review` (#1273,
  #1270 / PR #1280).
- Filter the `local-cli-audit.yml` / `self-hosted-local-audit.yml.j2` matrix
  at the `prepare` stage, add `opened` to `clear-stale` triggers, harden
  `agent-pr-labeler` and custom clear-stale lane labels, and wire `checks: read`
  into `code-mower-thin.yml.j2` and `.github/workflows/code-mower-gate-reusable.yml`
  (#1274, #1270 / PR #1281).
- Strip trailing `@<ref>` workflow suffixes (preserving literal `.yml@`
  filenames) and support explicit `ci_workflows: []` zero-CI repo P2
  graduation in `p2_gate_bridge.py`, harden relocation provenance chaining and
  title corroboration in `p2_cap.py`, retain P2 cap eligibility under
  path-escalated policies in `config.py`, accept pre-fix `.yml@` and zero-CI
  baselines on upgrade / thin conversion, and set explicit
  `audit.p2_round_limit: 6` in `code-mower.yml` (#1275, #1268 / PR #1282).

## 1.11.2 — single-owner synchronize-race elimination, existing builder:* label matching, lane-scoped local dispatches, and zero-override upgrades

Code Mower 1.11.2 enforces single-owner separation between `agent-pr-labeler`,
`clear-stale`, and `local-audit-request`, eliminates the three-way
`pull_request: synchronize` race, adds fallback matching for existing
`builder:*` labels on non-prefixed branches honoring
`merge_authority_excludes_author`, scopes `code-mower-local-review` dispatches
by optional `lane`, and maintains zero-override
`v1.6.1`/`v1.6.2`/`v1.8.0`/`v1.11.0`/`v1.11.1` workflow upgrades on top of
v1.11.1. See the [release notes](docs/v1112-release-notes.md) and the
[qualification contract](docs/v1112-qualification.md).

- Extend `_agent_pr_label_rules()` in `src/code_mower/init.py` to emit rules
  for lanes configured in `builder_identity.labels` alongside
  `branch_prefixes`, thread `merge_authority_excludes_author` and
  `review_hygiene` clear-stale lane membership into
  `code-mower-agent-pr-labeler.yml(.j2)`, match `branch_prefixes` first then
  case-insensitive existing PR `builder:*` labels (including aliases) on
  non-prefixed branches (`agy/*`, `feat/*`, `fix/*`) while honoring
  `merge_authority_excludes_author`, delegate stale terminal-label cleanup for
  `review_hygiene` lanes strictly to SHA-aware `clear-stale` (preserving legacy
  `synchronize`/`reopened` rearming for lanes without `clear-stale`), match
  live labels case-insensitively (`grep -Fixq`), and skip Apply when no label
  additions or removals are planned (#1264, #1267).
- Trigger `review-clear-stale.yml(.j2)` and
  `.github/workflows/{claude,codex}-clear-stale.yml` on
  `[synchronize, reopened]`, trigger `local-audit-request.yml(.j2)` on
  `[opened, reopened, synchronize, labeled]` with job-level per-lane
  concurrency, scope `code-mower-local-review` dispatches with optional
  `client_payload.lane` from `clear_stale.py` and `local-audit-request.yml(.j2)`
  validated in `audit_publication.py prepare-review` (`requested_lane`) and
  honored in `self-hosted-local-audit.yml.j2` /
  `.github/workflows/local-cli-audit.yml` to prevent duplicate matrix runs,
  preserve `clear_stale.py` fallback dispatch when the webhook event snapshot
  lacked `needs-*` or a custom dispatch event name is configured, and keep
  `--dispatch-workflow` deduplicated (#1264, #1267).
- Record reverse baselines across `code-mower-agent-pr-labeler.yml.j2`,
  `local-audit-request.yml.j2`, `review-clear-stale.yml.j2`, and
  `self-hosted-local-audit.yml.j2` in
  `src/code_mower/templates/upgrade_workflow_baselines.json`, reconstruct
  legacy prefix-only `agent_pr_rules_json` for pre-`rule_builder_labels`
  baselines, and select the minimum-override prior match in
  `_match_prior_workflow_baseline` in `src/code_mower/upgrade.py` so
  unmodified `v1.6.1`, `v1.6.2`, `v1.8.0`, `v1.11.0`, and `v1.11.1`
  repositories upgrade cleanly with zero spurious `preserved_overrides`
  (#1264, #1267; deferred edge cases tracked in #1270).

## 1.11.1 — standalone P2 gate bridge, GitHub App actor resolution, policy-aware P2 cap, and upgrade permission hardening

Code Mower 1.11.1 hardens standalone P2 round-limit graduation, GitHub App
installation-token actor resolution, effective blocker-policy
`CODE_MOWER_P2_CAP_JSON` generation and upgrade toggling, CI/anti-gaming
evaluation, and upgrade executable-bit preservation on top of v1.11.0. See the
[release notes](docs/v1111-release-notes.md) and the
[qualification contract](docs/v1111-qualification.md).

- Verify that the real `apply_init_plan` standalone `tools/` bundle
  (`tools/decisions.py`, `tools/audit_labeler_lib.py`, and
  `tools/p2_gate_bridge.py`) imports cleanly under isolated `python -I` with
  zero stubs and zero `src/` on `PYTHONPATH`, export `CODE_MOWER_GATE_APP_SLUG`
  from `actions/create-github-app-token` (`app-slug`) across
  `code-mower-gate.yml.j2`, `.github/workflows/code-mower-gate.yml`, and
  `.github/workflows/code-mower-gate-reusable.yml` (allowlisted in
  `agent_rules.py`), and resolve `<app-slug>[bot]` directly in
  `p2_gate_bridge._resolve_posting_actor_login` for GitHub App installation
  tokens without failing GraphQL `viewer` queries (#1252, #1265).
- Resolve effective blocker severities (`effective_blocker_severities_from_config`
  in `config.py` with a standalone `tools/` fallback in `p2_gate_bridge.py`)
  combining `audit.blocker_severities` and explicit `audit.policy_profile`,
  auto-disabling `CODE_MOWER_P2_CAP_JSON` (and omitting default `checks: read`
  and P2 CI `workflow_run` triggers / `CODE_MOWER_GATE_CHECKS_TOKEN`) in
  `init.py` and `upgrade.py` when `P2` is non-blocking while supporting clean
  disable/re-enable upgrades and thin conversions without disturbing genuine
  custom permissions (#1252, #1265).
- Share canonical auxiliary non-CI Code Mower workflow exclusions across
  `_discover_pr_ci_workflows` and `_gh_check_ci_passed`, require at least one
  non-skipped `conclusion == "success"` `github-actions` check run per required
  CI suite, fail closed on truncated or incomplete `PASS` findings in
  `_parse_audit_comment_findings`, block false `round_reduction` progress for
  relocated finding IDs and normalized titles via a filename-order-independent
  withheld relocation pool in `src/code_mower/p2_cap.py`, preserve executable
  (`0o755`) permission bits on `tools/lanes/lineage-producer.sh` during
  `init`/`upgrade`, and prepend the `v1.11.0` baseline in
  `src/code_mower/templates/upgrade_workflow_baselines.json` (#1252, #1265;
  deferred edge cases tracked in #1268).

## 1.11.0 — fail-closed delta fix-round audits, bounded P2 round-limit graduation, companion init scaffolder, and GraphQL gate override resilience

Code Mower 1.11.0 delivers fail-closed delta-only fix-round audits, bounded
autonomous `audit.p2_round_limit` graduation with live standalone and reusable
gate wiring, turnkey `code-mower companion init` scaffolding for Devin Bot and
Grok Bot, and reverse-paginated GraphQL `timelineItems` `gate:override`
verification plus v1.10.0 polish on top of v1.10.0. See the
[release notes](docs/v1110-release-notes.md) and the
[qualification contract](docs/v1110-qualification.md).

- Add immutable `CODE_MOWER_DELTA_ENVELOPE` metadata and fail-closed
  `evaluate_delta_eligibility` (`delta_envelope.py`), hardened read-only
  `inspect_git_delta` and delta-scoped fix-round prompt builder
  (`delta_prompt.py`), and live delta-only fix-round wiring in
  `codex_audit_pr.py`, `claude_audit_pr.py`, `audit_publication.py`, and
  `tools/audit_publication.py` with Codex read-only worktree isolation,
  cryptographic `blocker_details_sha256` archive binding, strict CommonMark
  `## Prior Blocker Dispositions` verification, submodule-gitlink rejection,
  tool-less Claude fail-closed `DELTA_WORKTREE_ACCESS_REQUIRED` with envelope
  emission, `include_delta_context` / private-evidence opt-outs, and atomic
  delta metadata writes (#1250, #1253, #1257, #1259).
- Add bounded `audit.p2_round_limit` (default `6`,
  `p2_limit_require_owner: false`, `p2_followup_issue: auto`) config and
  anti-gaming per-subset historical-minimum evaluator (`p2_cap.py`) with an
  unbypassable `P0`/`P1`/CI safety floor, file-locked autonomous graduation
  executor and idempotent follow-up issue writer (`p2_graduation.py`), and
  live standalone/reusable gate bridge (`p2_gate_bridge.py`) with PR-bound CI
  workflow verification, PR CI `workflow_run` trigger discovery, standalone
  `tools/` support helpers, and opt-in read-only
  `CODE_MOWER_GATE_CHECKS_TOKEN` forwarding for `v1.11.0+` thin callers
  (#1252, #1254, #1258, #1260).
- Add `code-mower companion init` (`companion.py`) to scaffold Devin Bot and
  Grok Bot companion instructions directly from canonical `integrations/`
  templates (packaged across wheels, sdists, Docker images, and standalone
  materialized packages) with `github.com` remote slug/default-branch
  detection, `--check` drift detection, atomic writes, and symlink/path
  containment (#1251, #1256).
- Switch `code-mower-gate.yml.j2`, `.github/workflows/code-mower-gate.yml`, and
  `.github/workflows/code-mower-gate-reusable.yml` to unified reverse-paginated
  GraphQL `timelineItems` queries to prevent GitHub's ~310-event timeline cap
  from dropping recent `gate:override` or force-push events on long-lived PRs,
  plus competing gate-workflow detection in
  `doctor_checks/provider_review_hygiene.py`, confirmed remote-absence handling
  in `lane_status.py`, `--repo`/`--pr` flags in `docs/thin-onboarding.md`, and
  per-submodule ignore overrides in native `codex exec review` fallback
  (#1247, #1255).

## 1.10.0 — thin 1-file profile, configurable blocker severities, companion bot templates, pin-only upgrades, and fast YAML parsing

Code Mower 1.10.0 delivers `<3`-minute 1-file thin onboarding, configurable
`audit.blocker_severities` policy with a mandatory `P0`/`P1` floor, official
Devin Bot and Grok Bot companion templates, `code-mower upgrade --pin-only`,
and ~20x faster upgrade and workflow actionlint YAML parsing on top of v1.9.0.
See the [release notes](docs/v110-release-notes.md) and the
[qualification contract](docs/v110-qualification.md).

- Add `code-mower init --profile thin` (`templates/workflows/code-mower-thin.yml.j2`,
  `docs/thin-onboarding.md`) generating only `.github/workflows/code-mower.yml`,
  minimal `code-mower.yml` (preserving existing config in-place when adding
  `profiles.thin`), and `.code-mower/AGENT_RULES.md` with zero `tools/*.py`
  mirrors, plus `upgrade --pin`, `.yml`/`.yaml` gate coexistence and
  policy-profile parity guards, thin-aware `lane_status` rerun commands, and
  `doctor --adoption --profile thin` (#1236, #1246).
- Add configurable `audit.blocker_severities` in trusted default-branch
  `code-mower.yml` (`config.py`, `codex_audit_pr.py`, `claude_audit_pr.py`,
  `preflight.py`, `delta_audit.py`, `policy_profiles.py`) with a mandatory
  `P0`/`P1` floor, `P3` rejection, critical-path escalation under advisory
  `P2`, and fail-closed unreadable policy handling (#1238, #1245).
- Add official Devin Bot and Grok Bot companion templates under
  `integrations/devin-bot/` and `integrations/grok-bot/` with contract tests
  (`tests/test_companion_bots.py`), external auditor separation of duties,
  head-SHA-bound `audit-findings` wakeups, and post-commit preflight ordering
  (#1237, #1243).
- Add `code-mower upgrade --pin <ref> --pin-only` (`upgrade.py`) to update
  `tools/code_mower_standalone_pin.env` (with strict single-line POSIX shell
  validation and LF canonicalization) and `.code-mower/AGENT_RULES.md`
  (preserving local customizations unless `--force` is passed) without
  requiring `code-mower.yml`, keeping custom workflows read-only with advisory
  `manual_review` hints for outdated `code-mower==<version>` pins (#1232,
  #1239).
- Speed up upgrade and workflow actionlint YAML parsing ~19.9x (`214s -> 11s`
  on `tests/test_upgrade.py`) via PyYAML `CSafeLoader` / `CBaseLoader`,
  bounded LRU caching, and identical-workflow short-circuiting across
  `upgrade.py`, `workflow_actionlint.py`, and `tools/workflow_actionlint.py`
  (#1235, #1244).

## 1.9.0 — self-update, agent setup, runner management, private-repo findings, and doctor hardening

Code Mower 1.9.0 delivers zero-friction CLI and runner upgrades, multi-agent
onboarding, self-hosted runner fleet management, opted-in sanitized
private-repo findings, and governance/doctor hardening on top of v1.8.0. See
the [release notes](docs/v190-release-notes.md) and the
[qualification contract](docs/v190-qualification.md).

- Add `code-mower self-update` (`self_update.py`) to detect `uv`/`pipx`/`pip`
  ownership safely, refuse unmanaged or non-PyPI direct-URL environments,
  upgrade with no-downgrade defaults, and automatically upgrade a detected
  local `audit-runner-venv` unless `--skip-runner-venv` is passed (#1220,
  #1221, #1223, #1240).
- Add `code-mower agent setup` / `agent status` (`agent_setup.py`) to save and
  report default AI builder identity and commit-trailer provenance, plus
  auto-detected builder identity in `code-mower preflight` (#1220, #1222).
- Add `code-mower runners status / upgrade / add` (`runners.py`) for local and
  validated SSH multi-repo self-hosted audit runner management with
  `CODE_MOWER_PYTHON` venv containment, LaunchAgent/systemd health checks,
  secret-free `ACTIONS_RUNNER_INPUT_TOKEN` registration, and ordered
  `manual_follow_up` commands for service startup and GitHub API online/label
  verification (#1223, #1240).
- Allow private repositories to opt in to bounded PR-level finding summaries
  (`publication.include_structured_findings: true`, keeping full review bodies
  local with best-effort pattern-based sanitization; see
  [docs/local-audit-runner.md](docs/local-audit-runner.md)), normalize
  temp-worktree paths, and add `code-mower audit-findings` (`audit_findings.py`)
  to inspect exact blocking PR findings (#1225, #1226, #1227).
- Enforce author exclusion in `clear_stale`, preserve
  `CODE_MOWER_BUILDER:<vendor>` detection across blank-line `Co-Authored-By:`
  trailers (Devin), and upgrade `code-mower preflight` to a single-pass
  exhaustive prompt (#1228, #1229, #1231, #1233).
- Make `doctor --adoption` GitHub-App-aware: hard-fail and add
  `--fix-branch-protection` for `app_id=15368` Commit statuses deadlocks, flag
  human owner logins in `*_BOT_AUTHORS`, and skip unrequired `DISPATCH_TOKEN`
  nags (#1224, #1230, #1234).

## 1.8.0 — code-mower upgrade, trailer author-exclusion, canonical agent rules, reusable gate, delta re-auditing, execution sandbox, and local replay

Code Mower 1.8.0 delivers the Wave 2 adoption, governance, and audit-execution
milestone on top of v1.7.0. See the
[release notes](docs/v180-release-notes.md) and the
[qualification contract](docs/v180-qualification.md).

- Enforce PR-side cross-vendor author exclusion from
  `CODE_MOWER_BUILDER:<vendor>` commit trailers in the gate and audit workflows
  (#1206, #1209).
- Add single-command `code-mower upgrade` (`upgrade.py`,
  `templates/upgrade_workflow_baselines.json`) preserving custom repository
  workflow permissions, App-token bindings, wrappers, and lane docs with
  SHA-256 baseline verification and symmetric fail-closed structural diffing
  (#1207, #1213).
- Emit a single canonical `.code-mower/AGENT_RULES.md` (`agent_rules.py`) and
  an optional thin reusable `workflow_call` gate
  (`.github/workflows/code-mower-gate-reusable.yml`) (#1208, #1215).
- Activate live `--delta-context` stateful delta re-auditing (`delta_audit.py`)
  with convergence telemetry and configurable path-aware `solo`, `team`, and
  `regulated` blocker policy profiles (`policy_profiles.py`) (#1176, #1196,
  #1198, #1199, #1210, #1216).
- Add a pre-baked read-only execution-capable audit sandbox helper and
  container layer (`execution_sandbox.py`, `docs/execution-sandbox.md`)
  (#1086, #1211, #1217).
- Add zero-setup local retroactive PR replay (`code-mower replay --last N`,
  `replay.py`), an offline cross-vendor calibration and orthogonality benchmark
  engine (`calibration_benchmark.py`), and sanitized findings in
  `docs/calibration-results.md` (#1178, #1203, #1212, #1214).
- Add durable SQLite operator storage, singleton lease, fenced idempotency
  ledger, retention prune, redacted export, rollback rehearsal, and
  observe-only `ShadowOperator` Board lifecycle projection (`operator_store.py`,
  `operator_store_ops.py`, `shadow_operator.py`) (#1087, #1089, #1200, #1201,
  #1205); add pinned ACP registry parsing, bounded offline cache, lock records,
  and drift detection (`acp/registry.py`) (#1118, #1202); add advisory PR-size
  and complexity `doctor` guardrails (`pr_budget.py`) (#1179, #1197); and
  document Codex provenance and pre-push peer review conventions (#1204).

## 1.7.0 — GitHub App gate reconciliation, Linux container runtime, ACP transport, and local preflight

Code Mower 1.7.0 ships the foundational v1.7 runtime capabilities alongside
workflow, gate, runner, and CI reliability hardening. See the
[release notes](docs/v170-release-notes.md) and the
[qualification contract](docs/v170-qualification.md).

- Add GitHub App service credentials, DB-free webhook and periodic gate
  reconciliation publishing `code-mower/gate`, and gate container packaging
  (#1088, #1170, `docker/gate.Dockerfile`, `docs/github-app-setup.md`).
- Package a non-root Linux runtime container (`docker/runtime.Dockerfile`),
  Docker Compose pilot overlays (`docker/compose.yaml`,
  `docker/compose.secrets.yaml`), secret-file entrypoint hydration
  (`container_entrypoint.py`), and `code-mower doctor --container` diagnostics
  (#1086, #1187, `docs/linux-container-runtime.md`).
- Add the optional `acp` extra and shared Python ACP v1 stdio client with
  capability negotiation (#1115, #1169, `docs/acp-transport.md`), plus the
  fail-closed validated results boundary and sanitized Board/usage telemetry
  (#1116, #1171).
- Add local pre-flight adversarial audit via `code-mower preflight` (#1175,
  #1186).
- Support opt-in sanitized findings summaries on audit publication and expose
  read-only `audit_verdict_get` via MCP (#1152, #1165).
- Support optional SHA-pinned GitHub App tokens with `github.token` fallback
  in generated workflows while keeping private keys off self-hosted audit
  runners (#1185), and add quiet label-write tokens plus newest-first
  `head_sha` attestation short-circuiting to eliminate App-token label storms
  (#1188, #1189).
- Harden doctor, worktree, gate, labeler, and audit subprocess behavior:
  detect GitHub's public-repo `pull_request_target` default policy block in
  `doctor` (#1166), skip redundant remote base fetches when local
  `origin/<base>` matches live PR base SHA (#1180), retry transient seal step
  propagation lag in `submit-staged` (#1181), decode GitHub transport payloads
  under a bounded 8 MiB cap (#1182), provide an ephemeral per-run `0o700`
  scratch `TMPDIR` to read-only Codex audit subprocesses (#1184), revalidate
  the auto-merge authorization label before every retry attempt (#1192), and
  skip stale-head audit comments during decision reconciliation (#1193).
- Tier PR CI to parallel Python 3.12 unittest execution while preserving the
  full Python 3.12–3.14 matrix on `release/*`, `main`, and tags (#1190, #1191);
  bump `pytest` to `9.2.0` and widen `mcp` to `<2.4` (#1161); consolidate
  GitHub Actions SHA pin updates (#1162); add `.github/CODEOWNERS` (#1163);
  and publish the sanitized Phase 0B empirical cross-vendor interop matrix
  (#1168), `v2-strategy-synthesis.md` sync (#1164), and Day 1–2 operational
  roadmap updates (#1183).

## 1.6.2 — workflow, audit, Antigravity orchestrator, and release-binding reliability

Code Mower 1.6.2 consolidates workflow and audit reliability fixes, first-class
owner-directed Antigravity orchestrator support, doctor and contextual Codex
audit fixes, hardened release-event candidate binding, and gate/labeler
rate-limit and concurrency protection. See the
[release notes](docs/v162-release-notes.md) and the
[qualification contract](docs/v162-qualification.md).

- Support Antigravity as a first-class owner-directed orchestrator (#1135):
  - Add `antigravity` to guided private context hosts/recipients (`context_delivery`,
    `context_prepare`, `context_guided`, `context_command`).
  - Support explicit `role_policy.<product>.<role>.owner_override: true` (reported
    transparently as `qualification: "owner_override"` while preserving `enabled: false`,
    transport capability, and bounded-work enforcement) and add the maintained
    `antigravity-orchestrator-v1` qualification record.
  - Add the headless/service-mode `supervisor_antigravity.AntigravityRuntime`
    adapter (`agy --input-format stream-json --output-format stream-json` with
    session-only `--settings` strict deny rules, `--sandbox`, `--new-project`,
    `--disable-slash-commands`, and `--json-schema`) and require maintained
    qualification or explicit `owner_override` in `Supervisor`.
  - Auto-detect `antigravity` in `session start` and `context attach` when
    `ANTIGRAVITY_AGENT` is truthy and `--host`/`CODE_MOWER_HOST` are unset.
  - Add `antigravity` to `builder_identity` (labels, branch prefixes, trailers),
    set `Participant("antigravity").builder_lane = "antigravity"`, and update
    canonical provider/session/qualification documentation.
- Default the generated gate-health workflow to an hourly schedule (#1128,
  `owner_surface.gate_health_cron: "7 * * * *"`) instead of every 15 minutes.
  On private repositories each run bills a full hosted minute, so the old
  default spent about 2,900 Actions minutes a month per repository. Repos that
  set `gate_health_cron` keep their value; set `"*/15 * * * *"` to restore
  faster alerting. Each run judges the state at that moment, so on the hourly
  default a stall that runs past its threshold but clears before the next run
  raises no alert.
- Harden local audit publication and gate workflows: scope
  `local-audit-publication.yml` concurrency per artifact digest (#1130/#1138),
  paginate remaining PR label reads in `code-mower-gate` (#1131/#1140),
  dispatch local review after `clear-stale` requeue (#1132/#1139), recompute
  gate and audit labels on `CODE_MOWER_DECISION` comments (#1133/#1137), and
  dispatch gate recomputation from an `always()` finalizer (#1134/#1141).
- Eliminate gate and labeler GitHub REST rate-limit amplification (#1153/#1154):
  short-circuit stale-SHA, wrong-PR, and untrusted comments before API lookups,
  cache per-pass lookups via `GitHubActionsAttestationCache` with a fresh final
  reconciliation cache and superseding current-head protection, and isolate
  `code-mower-gate.yml` job concurrency across disjoint head- and
  type-namespaced groups.
- Pass repository configuration to `lane_transport()` in `doctor` checks
  (#1136/#1145), annotate 1-based diff line numbers in contextual
  `codex exec -` reviews (#1142/#1147), and close `urllib.error.HTTPError`
  responses in `github_request()` to eliminate Python 3.14 `ResourceWarning`
  leaks (#1150).
- Derive release-event candidate runs from the exact validated release commit
  SHA via paginated `scripts/release_candidate.py resolve-run` (verifying
  `total_count` pagination completeness and remote tag peel) instead of reading
  a mutable cross-release repository variable (#1125/#1148).
- Accept the `#1096` v1.7 Operator re-scope ADR (#1146) and publish the
  refreshed v2 strategy synthesis and roadmap (#1126, #1143, #1144, #1149,
  #1155).

## 1.6.1 — runner and merge-authorization reliability

Code Mower 1.6.1 is a focused maintenance release for self-hosted reviewer
authentication diagnostics and explicit unattended-merge authorization. See
the [release notes](docs/v161-release-notes.md) and the
[qualification contract](docs/v161-qualification.md).

- Make runner authentication diagnosis use the exact private service
  environment, and let Claude bounce isolate revoked setup-token overrides
  without removing the durable token from real audit processes.
- Keep a green Code Mower gate status-only unless the pull request has an
  explicit `code-mower:auto-merge` authorization label revalidated immediately
  before the head-pinned merge request.
- Read every current PR-label page before authorizing an unattended merge, and
  account for the one-second precision of macOS listener start times when
  comparing them with private runner-environment mtimes.

## 1.6.0 — operational clarity and minimum telemetry

Code Mower 1.6.0 makes local operational state safer to interpret and adds a
closed, metadata-only lifecycle-summary contract for the optional Slack control
surface. See the [release notes](docs/v160-release-notes.md) and the
[qualification contract](docs/v160-qualification.md).

- Reconcile doctor warnings with their JSON states and keep hosted-only checks
  out of ordinary local adoption diagnostics (#1064 / #1099).
- Replace managed Board services atomically, verify either the new or restored
  binding from host state, and refuse ambiguous reconciliation (#1082 / #1100,
  hardened by #1103).
- Filter Board inventory by identity-verified repository, expose invoking,
  serving, installed, managed-service, and restart state consistently, and give
  stale managed or transient Boards an exact recovery command (#1063 / #1109).
- Treat an ordinary pull request with no Code Mower provenance as neutral
  `unmanaged`, while keeping a visible malformed Code Mower claim actionable
  and fail-closed (#1083 / #1097).
- Make adoption diagnostics share-safe by default and require an explicit local
  view for private paths and identifiers (#1084 / #1102).
- Isolate spend evidence across repositories and attach a pre-PR builder record
  only when its branch exactly matches one fetched pull request, improving cost
  coverage without exporting new fields or private data (#1106 / #1108).
- Bound GitHub audit-comment history by response, aggregate-byte, item, and
  request-page budgets; adaptively restart smaller pages; prove a stable
  terminal history; and fail closed on omissions, duplicate or changed IDs,
  truncation, and exhausted budgets. Recognize lineage controls only as exact
  standalone HTML comments outside fenced Markdown, while malformed controls
  from trusted authorities remain fail-closed (#1104 / #1107).
- Freeze the provider-neutral `code_mower.controlSurfaceSessionSummary.v1`
  contract, its accepted and rejected fixtures, capability gate, transition
  suppression, local Board projection, and metadata-only cloud emitter
  (#921 / #1098).

## 1.5.2 — documentation and repository maintenance

Documentation ownership, maintained user journeys, release identity, and package templates now have one validated source each. See [release notes](docs/v152-release-notes.md) and the [qualification contract](docs/v152-qualification.md).

- Classify every document as canonical, supporting, frozen, or archived; generate the documentation index; and enforce ownership, links, frozen hashes, and current-pin rules in CI (#1074).
- Consolidate installation, first use, upgrades, Board operation, and troubleshooting into one maintained journey while removing copied setup blocks (#1075).
- Drive release identity, candidate construction, documentation rendering, and qualification from `release.yml` (#1076).
- Author package templates only in `src/code_mower/templates/`, project consumer paths during materialization, and verify fresh-package byte parity (#1077).
- Install the release-manifest parser dependencies before publication verifies the retained candidate on a clean runner (#1080).

## 1.5.1 — release

Cross-provider installation, audit provenance, safe initialization, remote-observer diagnostics, and Board/status clarity. See [release notes](docs/v151-release-notes.md) and the [qualification contract](docs/v151-qualification.md).

- Local audit publication now binds each reviewer seal to the exact Actions
  job, matrix lane, run, and first attempt that produced it. Independent Codex
  and Claude lanes in one run no longer make publication ambiguous, while a
  missing, duplicate, wrong-job, or wrong-attempt seal still fails closed
  (#1032).
- `code-mower init --easy` now preserves an existing root `code-mower.yml` for
  previews and staged applies. Applying packaged starter defaults beside an
  existing config requires `--packaged-starter`, remediation prints exact
  preview/apply commands, and generated lane-config paths are unique (#1054).
- `doctor --adoption --orchestrator-only --repo OWNER/REPO` now works without a
  checkout config through a labeled packaged-starter observer plan. It keeps
  unselected local wrappers, providers, campaigns, Cloud upload, and pytest
  checks quiet; omits checkout workflow checks when no checkout exists; keeps
  repository Actions secret checks distinct; and removes local paths from this
  share-oriented report (#1053).
- Lane status and the Board now preserve readable PR and gate state when no
  lineage policy is configured, label lineage as optional with the command
  needed to evaluate it, and distinguish that posture from unreadable lineage
  metadata. Empty recent workflows render as `none`, and the Board header
  names the serving version explicitly (#1055).
- Hosted-agent installation guidance now includes a Python-based uv bootstrap
  that does not pipe a remote script into a shell. Remote-only orchestrators
  get an explicit packaged-starter doctor command, doctor JSON is identified as
  local path-bearing evidence, and session guidance states that role admission
  still applies to `--dry-run` and `--no-lease` (#1050).
- Local pytest runs now execute release-workflow shell snippets with the same
  Python interpreter that launched the suite and disable interactive Git
  credential prompts, keeping heterogeneous developer hosts deterministic
  (#1050).

## 1.5.0 — release

Supervised private-workspace Slack preparation and supervisor v2, Graphify
compatibility and query-reader parity. See [release notes](docs/v150-release-notes.md)
and the [qualification contract](docs/v150-qualification.md).

### Added

- Explicit `slack setup` hosted manifest and redacted `slack doctor` (#1024).
  Default install remains Slack-free. Offline snapshots never prove live readiness.
  Basic private-workspace interaction only; telemetry/Board links and rich UX
  remain v1.5.1. Audit publication binds the current head reliably (#1025).

- Supervisor v2 owns checkpointed `clarify` answers and explicitly authorized
  `fix` requests under the original claim, provider binding, live lease and
  cumulative ACU cap (#1017). Private input resolution, fsynced pending intents,
  exact-head independent review, bounded fix/review allowances and saved
  duplicate outcomes prevent implicit recovery or ambiguous message replay.
  The packaged v1 schema, fixtures and five-operation enum remain frozen.
  Live canaries and deployment require the immutable v1.5.0 package and
  separate authorization. No hosted canary or provider qualification is claimed.

- Release campaigns can authenticate their isolated Codex home on a headless
  Linux host that has no OS keyring. `CODE_MOWER_CODEX_CAMPAIGN_AUTH_MODE=file`
  explicitly selects the maintained CLI's file credential store for that home;
  unset (or `keyring`) keeps the existing keyring-default behaviour unchanged. The
  CLI's `auto` and `ephemeral` stores are refused because neither names one
  explicit, durable source, and any unrecognized value fails closed in both the
  campaign adapter and doctor rather than becoming a readiness pass. File mode
  keeps the same restricted provider configuration, workspace containment, and
  `0700`/`0600` credential boundary; it adds no ambient-home or ambient-token
  fallback, copies no credential into the model-readable workspace, and drops
  the keyring session variables from the adapter's child environment. Doctor
  and the adapter resolve the source through one shared helper, so a missing or
  unusable credential is a bounded owner action that removes Codex from
  `ready_providers`, and the headless keyring remediation now names the
  supported alternative. Ordinary adoption with no campaign intent still asks
  the owner for nothing. See `docs/release-qualification.md`, "Headless Linux
  campaign authentication".

- `code-mower migration setup-drift` now states what it compared. Text and JSON
  name both operands — the generated setup from the installed Code Mower package
  (source) and the tracked repository files (target) — define every
  classification on those operands, and mark which side owns each reported path
  (`side` in JSON, `side=` in text). Because the comparison is presence and
  bytes, a `differs` entry explicitly does not claim either side is newer. The
  preview/review/apply posture, redaction, standalone-pin hints, and
  superseded-bridge guidance are unchanged, and every previously published JSON
  key keeps its meaning; the metadata is additive, so an older report without a
  `comparison` block still renders.

- The optional Devin setup prompt moved out of the universal orchestrator prompt
  into `docs/devin-setup-prompt.md`. The prompt pack keeps a short opt-in
  pointer plus the authority and lease guardrails that apply to every
  participant. Install and upgrade verification now lead with the maintained
  concise doctor view (`doctor --adoption --repo OWNER/REPO --concise`) while
  keeping the same posture available as full text (`--advanced`) and
  machine-readable JSON (`--json`).

### Fixed

- The hosted Slack manifest now pins the dedicated production `workers.dev`
  OAuth relay instead of a customer-zone custom domain. Cloudflare Security
  Analytics samples all traffic for customer zones and can retain OAuth query
  strings even when Worker logs and traces are disabled; the production route
  keeps preview URLs, custom domains, and zone routes out of the callback path
  (#1037). The prior v1.5.0 candidate is invalidated and must be rebuilt.

- The final candidate now requires the reviewed post-#1037 documentation head.
  The v1.5.0 qualification page is the immutable contract; sanitized observed
  results live on #923 and the GitHub Release. The publication runbook creates
  the Release from the retained wheel/sdist, verifies its assets and the
  non-publishing release-event workflow, and removes the temporary candidate
  lookup variable while leaving both publish switches explicitly disabled.

- Release publication now checks the selected tag against package metadata,
  the opening README release statement, and the active CHANGELOG entry before
  either TestPyPI or PyPI can run. The same release-readiness check runs in CI
  before tagging and rejects unfinished publication promises. Release jobs
  resolve the selected tag to its commit, validate that checkout, and pass the
  exact SHA to candidate verification. Manual dispatch additionally requires
  that tag commit to match the supplied expected SHA (#1014). The immutable
  merge-SHA wheel/sdist pair is built and qualified before tagging, then reused
  without rebuilding for publication (#1027).

- A doctor snapshot taken while a Board is still binding its port no longer
  reports that no Board is running moments before `board list` lists it. Board
  visibility gets one short bounded re-observation (default 2s, capped at 10s,
  `CODE_MOWER_BOARD_STARTUP_GRACE_SECONDS=0` to disable) for exactly that case.
  A visible Board is reported immediately with no wait, so a stopped,
  wrong-repository, stale-version, or unhealthy Board is never hidden by the
  grace, and an unavailable listener inventory is still reported as a tooling
  gap rather than retried. The observation is never synthesized: the reported
  Boards are whatever the final poll returned, and the timing evidence
  (`startup_grace`) is recorded alongside the check. Waiting is opt-in: the
  `doctor` command asks for it because a person is reading that snapshot, while
  library callers keep the single observation.

- The local lane runner can drive a repository whose name contains `.`. The
  stable lineage writer identity and the supervised round ID used to be the
  pasted `<lane>-<owner>__<name>` slug, which the supervised-round identifier
  alphabet (`[A-Za-z0-9_-]{1,100}`) rejects, so an otherwise eligible dotted or
  very long slug was refused before the provider ever launched. Both identities
  now come from one canonical derivation, exposed as `code-mower lane-delivery
  writer-id`. It preserves every identifier the supervised round already
  accepted, so no persisted private lineage record is rewritten and a
  continuation still matches its stored writer; only a slug the alphabet, the
  100-character cap, or a unique `owner__name` boundary cannot carry is encoded
  with a digest of the exact lane and repository. An encoded identity always
  begins `<lane>--` and a preserved one never does, so two repositories can
  never share one writer identity. Round validation is unchanged, and an
  installed CLI without the derivation is refused by an explicit probe at the
  runner's initial capability gate — before target selection, any handoff
  reservation, acceptance or comment, writer registration, or a provider
  launch — rather than at launch.

- Graphify inventories larger than 256 KiB now use a separate bounded 16 MiB
  provider-manifest reader without relaxing file coverage or hash checks.
  Oversized provider manifests explicitly refuse publication. The accepted
  provider's `doc_ref` nodes are recognized as non-code exclusions, and related
  test queries recognize JavaScript/TypeScript `.test`/`.spec` and `__tests__`
  conventions and import relationships without claiming execution coverage.

- Graphify search readiness now comes from the installed query reader, not
  from the lifecycle alone (#1029). `context-graph build`, `refresh`, `status`
  and `connection-status` read the published generation the same way a query
  does. They report `search` and a metadata-only `query_reader` verdict beside
  the generation state, and exit non-zero or withhold `authorization` unless
  the reader can consume the generation. So `status`, `connection-status` and
  a real query agree. A known provider/reader mismatch, such as a `doc_ref`
  generation meeting the `v1.4.2` reader, reports `reader_incompatible`. Its
  remediation names the installed Code Mower and the release that reads it,
  and does not call the generation `unreadable`. A generation from an
  unreviewed provider gets a rebuild-or-upgrade remediation. Reviewed means
  the exact distribution and version (`graphifyy==0.9.58`), not the version
  alone. Unknown
  node types from the reviewed release still fail closed, and no verdict
  carries graph content, targets or local paths. Query summaries now report
  `generation_completeness` and `query_completeness` separately. A bounded
  answer that stopped at a budget, depth or document limit, or crossed an
  ambiguous relationship, stays `available` and usable, discloses
  `provider_has_more`, `unresolved_entities` or `document_limit`, and does not
  mark the generation incomplete. An answer whose only omission is
  `unresolved_entities` is `partial` too. Included in `v1.5.0` together with #1007.

## 1.4.2 — published

- `code-mower board service` manages a persistent local Board: render a
  reviewable definition, install, inspect, restart, and remove it. macOS uses
  launchd; other platforms refuse rather than calling a transient process a
  service. Restart is idempotent, replaces a stale managed binding atomically
  with rollback, and fails closed on stale arguments, mismatched ownership,
  another supervisor on the port, or an ambiguous repository selection. The
  serving gate validates port, repository slug, exact private repository path,
  installed version, serving version, and the exact argument list behind a
  delayed health check. Exact local paths stay local (#961).
  See [Board service lifecycle](docs/board-service-lifecycle.md).
- `code-mower board stop --repo OWNER/REPO` resolves one exact known binding.
  Selectors must agree: an ambiguous, duplicate, or contradicting
  repository/port/PID selection stops nothing, and a port a keepalive-managed
  service would immediately reclaim is refused instead of reported as
  stopped. `board list` now marks each Board managed or transient (#961).
- Board's work-first Now/Timeline/Releases/Health views, provider-neutral
  remote lifecycle observations, exact local work observations, and the
  qualified independent head-bound evidence and session-visibility
  composition ship in this release (PRs #999, #1000, #1001, #1002, #1003,
  covering issue #951's merged local-evidence code). No new cloud event field
  was added; Slack-specific and hosted cloud mappings remain #921.
- Version, changelog, release notes, current docs, and package/release
  qualification contracts updated for v1.4.2, distinguishing local Board
  visibility from future Slack/cloud mappings.
  See [release notes](docs/v142-release-notes.md) and the
  [evidence matrix](docs/v142-qualification.md) for inclusion and limitations.
- Published from release commit `55339bf1acf76d33be5937e80bdaad772e0b2bf5`
  under the annotated `v1.4.2` tag. Production PyPI publication, canonical
  cold install, the 1.4.1-to-1.4.2 upgrade, and restart verification against
  both observed local Board services (port 5332, `codemower-ai/code-mower`,
  plus one additional private-repository port, each restarted by its
  classified managed-or-transient posture) passed and closed #952. The #951
  bounded hosted Devin canary is a separate open boundary and is not claimed
  by this release.

## 1.4.1 — published

- Added inert `init --graphify` guidance for the accepted separate-environment
  0.9.58 pin; default installation stays free of Graphify dependencies/indexing.
- Clarified starter-to-installed Devin verification and 12-hour session lease
  discovery, renewal and same-ID cross-process release.
- Shipped versioned release gates, package materialization and qualification
  evidence for the accepted stabilization, lineage and Graphify baseline.
  See [release notes](docs/v141-release-notes.md) for inclusion and limitations.
  Publication, installed-package acceptance and the release-specific
  scorecard, campaign, Board and cloud evidence completed the #915 closeout.
- Shipped the typed builder-lineage contract -- immutable exact targets,
  validated contribution chains, explicit comment history and authority
  accounts, and contributor-aware reviewer admission -- together with the
  trusted lineage producer primitives for supervised takeover, same-writer
  delivery persistence, authenticated semantic publication, explicit
  builder-label reconciliation, and transport-preserving attribution. The
  independent workflow and runner assets stay opt-in materialization; normal
  init and automatic adoption are unchanged.
- Fixed Coworker fast-search responses carrying `source_id`, missing titles, or
  `Text` records so they retain cited evidence with explicit uncertainty.
  Records without provenance are never given invented citations, and
  response-format failures -- including nested SDK task-group errors -- no
  longer masquerade as access failures. A `no_data` response yields explicitly
  incomplete empty evidence, and local packet/storage failures and
  too-small text budgets report separate redacted diagnostics instead of
  blaming provider access.

## v1.4.0

Devin can act as an optional peer participant with a durable remote work-order
lifecycle, Graphify is a bounded optional local repository-graph provider, and
the Slack command and ingress foundation is in place. Claude Code + Codex remain
the first-run default and every new integration stays opt-in.

### Added

- One optional Devin setup and readiness path for the local CLI and the hosted
  v3 API, a provider-neutral remote session lifecycle, trusted hosted work
  orders, normalized local and hosted review evidence, and authorized context
  delivery to approved Devin roles.
- Graphify as an optional bounded local provider behind the packet contract,
  with an exact pin, revision-bound private graph state, no network access, and
  no default dependency.
- The Slack command and identity contract plus authenticated, durable, bounded
  ingress as a foundation for later worker delivery.
- A release-hygiene assertion and `release-readiness` check that fail when the
  committed `code-mower-package-manifest.json` version disagrees with
  `pyproject.toml` and `src/code_mower/__init__.py`.
- `code-mower session show --current` resolves the checkout's live orchestrator
  lease to its exact saved brief from any subdirectory, strictly read-only, with
  bounded nonzero guidance for absent, expired, malformed, missing, mismatched,
  symlinked, or raced state, and `lanes status` reports the same metadata-only
  `orchestrator_lease` state, provider, and expiry bound to the requested repo.

### Fixed

- A rejected work-order completion no longer projects a finished session. When a
  persisted rejection exists and the remote projection reports `complete`, the
  returned session projection is `running` / `result_not_ready` / `status`,
  while the authoritative rejection block, the durable remote record, and
  exact-round and pull-request verification are unchanged.
- Devin results are recovered across restarts and the merge boundary, running
  sessions holding a current-round result are recognized, GitHub bot login
  suffixes are normalized, and collection recovers after a stale completion.
- `code-mower init --builders LANES` now previews from the packaged starter
  config in a checkout without `code-mower.yml`, matching the documented first
  run and the existing `--with`/`--interactive` cold-start behavior. A tracked
  `code-mower.yml` still wins, preview stays the default, and an invalid lane
  name is reported on its own instead of as a configuration-loading error.

## v1.3.1

Code Mower can carry optional organizational context through the ordinary
Claude/Codex session workflow without copied packet handles, review revisions,
or private request files.

### Added

- Guided `session context prepare`, `deliver`, `attach`, `feedback`, and
  `status` commands that derive repository, work item, connection, policy and
  participants from protected session state.
- Context-aware work-order creation and session-start readiness using the same
  redacted vocabulary as context doctor.
- A provider-free two-host release qualification covering Codex and Claude as
  host, builder and independent reviewer across fresh process/store boundaries.

### Fixed

- Crash recovery preserves retrieval and attachment intent across every local
  mutation boundary, reconciles accepted GitHub writes, and requires explicit
  retry when an uncertain write cannot be proven current.
- Changed heads and refreshed packets retire stale bindings before replacement;
  peer-review selection excludes the builder's own lane.
- Readiness and session guidance now lead operators through the guided path
  while keeping lower-level commands available for expert automation.

## v1.3.0

Code Mower can optionally give its Claude and Codex participants the same bounded,
cited organizational evidence through an explicitly selected Coworker account.
Default setup remains Claude + Codex without a context-provider dependency.

### Added

- Provider-neutral context policies, immutable packets, citations, scope/expiry
  checks and a synthetic local-graph fixture for future adapters.
- Optional Coworker OAuth with signed account/workspace verification, OS vault
  storage, online refresh before retrieval/replay, and local-first disconnect.
- Bounded read-only retrieval, private work-order and reviewer delivery,
  context-revision-aware review validity, and private detailed review feedback.
- Optional init selection and shared redacted doctor/status/session readiness.
  Explicit unavailable-input declarations distinguish optional outages from
  required context; identity inspection is a local-terminal-only operation.
- A bounded two-case frozen-reference qualification with honest relevance and
  productivity limits. Graphify remains a separately tracked v1.3.x candidate.

### Fixed

- Required-context changes are read from trusted repository configuration on each
  gate run, so an older code-only review cannot survive a newly required input.
- Failed context attachment releases its local capacity; optional discovery
  failures preserve ordinary no-context audit behavior.

## v1.2.2

Code Mower v1.2.2 keeps Jira workflow state and Board current-state reporting
aligned with the work that is actually ready now, without changing merge-gate
semantics or the metadata-only privacy boundary.

### Fixed

- Jira PR synchronization can transition a tracked issue to its configured
  `Code Review` status when the current PR reaches the `ready_for_review`
  milestone. The transition remains explicit, dry-run first, idempotent, and
  restricted to the configured Jira workflow mapping (issue #862, PR #863).
- Board and `lanes status` collapse repeated runs of the same check context and
  provider or workflow to the newest timestamped result. Superseded failures
  remain historical evidence but no longer make current work appear blocked;
  GitHub's current merge and branch-protection state remains authoritative and
  separately reported (issue #861, PR #864).

## v1.2.1

Code Mower v1.2.1 hardens maintained Claude release qualification without
changing validation, retry policy, event shapes, or the metadata-only privacy
boundary.

### Fixed

- Claude qualification prompts now require non-negative integer step durations
  and an exact top-level arithmetic sum. Measured setup or serialization time
  is represented as an explicit overhead step, preventing independently
  estimated totals from being rejected after otherwise successful runs. The
  adapter still validates provider-authored evidence, fails closed on a
  mismatch, and never adds an automatic paid retry (issue #854, PR #855).

## v1.2.0

Code Mower v1.2.0 makes multi-agent orchestration safer and more portable
without changing the supervised-pilot posture or metadata-only privacy
boundary.

### Added

- Hosted release-campaign dispatch comments now include the exact shell-quoted
  `code-mower release qualify` command for their bound candidate and instruct
  providers to embed its generated adoption-result object unchanged. This
  removes schema improvisation while preserving strict campaign identity and
  result validation (issue #830).

- Controller decisions now record the orchestrator provider in local and
  metadata-only telemetry, so operators can compare coordination paths without
  collecting prompts, transcripts, or source (issue #839).

- Board shows the active local orchestrator lease, its holder, and expiry so
  another agent can distinguish an owned working copy from an abandoned one
  before attempting a mutation (issue #839).

- Cursor is qualified against the same session brief, Jira authority, local
  lease, and controller telemetry contract used by Codex and Claude. Atlassian
  MCP remains optional read/context enrichment; guarded Code Mower Jira REST
  commands remain authoritative for writes (issue #837).

- `code-mower session start` takes an explicit local single-orchestrator lease
  before saving a brief, so one working copy has one mutating orchestrator at a
  time. The lease is local coordination metadata only — repository slug,
  normalized orchestrator id, session id, acquired/renewed/expires UTC
  timestamps, and a schema version — written under a file lock through an
  atomic replace, and never uploaded. Under concurrent acquisition exactly one
  caller wins; a second live session is refused with the owner's actions. New
  `code-mower session lease show|renew|release` commands inspect, renew, and
  release it, and taking over a live lease is always explicit
  (`session lease release --force` or `session start --force-lease`). Expired
  and unreadable leases recover on the next start with no owner action, and
  read-only brief generation (`--dry-run`, `--no-lease`) needs no lease
  (issue #838).

- `code-mower session start` adds a `tracker` section to the operating brief
  when `tracker.kind` is `jira_cloud`, giving every selected orchestrator host
  (Codex, Claude, or others) an identical Jira authority, privacy, and
  mutation contract: Code Mower's Jira REST transport is authoritative for
  queue reads and all mutations, Atlassian Rovo MCP is optional local
  read/context enrichment only, and writes must flow through the guarded
  `code-mower tracker mutate` and `code-mower tracker pr-sync` commands. The
  brief names the configured Jira project by key or ID only. GitHub-only
  sessions are unchanged (issue #836).

### Documentation

- Public guides now distinguish the published v1.1.2 package from later
  source-only orchestration features and consistently describe the shared
  Codex, Claude, and Cursor contract. The v1.2.0 release closes that temporary
  source/package boundary (issue #848).

## v1.1.2

Code Mower v1.1.2 hardens Jira Cloud adoption for large and
create-metadata-limited projects without changing the GitHub-only default or
the metadata-only privacy boundary.

### Fixed

- Jira enhanced-search requests use bounded 25-item pages while preserving
  the existing 250-item default and 1,000-item hard queue coverage. This keeps
  metadata-rich project responses inside the transport response-size limit.
- Jira issue-type discovery falls back to the project issue-type endpoint only
  when the create-metadata inventory returns 404. Authentication,
  authorization, malformed, oversized, and create-field metadata failures
  continue to fail closed (issue #831, PR #832).

## v1.1.1

Code Mower v1.1.1 hardens hosted release qualification and campaign recovery.
GitHub remains authoritative for pull requests and merge gates; qualification
results and optional cloud uploads retain the metadata-only privacy boundary.

### Fixed

- GitHub-comment qualification transports reuse authenticated `gh` access
  when no configured token environment variable is set. Campaigns persist
  their issue binding for dispatch, watch, resume, retry, and result discovery;
  conflicting issue changes fail before polling or mutation (issue #817,
  PR #824).
- Provider-scoped trusted result-author additions can be declared at campaign
  creation, persist across polling and retries, and cannot be silently changed.
  Existing built-in authors and environment additions remain supported; login
  values stay out of Board and cloud uploads (issue #818, PR #823).
- Failed remote `package_install` steps require an actionable closed
  `failure_reason`. Provider instructions reserve `unknown` for failures that
  cannot be classified, while remote validation rejects missing or invalid
  reasons before accepting evidence (issue #819, PR #822).

## v1.1.0

Code Mower v1.1.0 adds opt-in Jira Cloud work tracking without changing the
default GitHub-only path. GitHub pull requests, checks, and merge gates remain
authoritative; Jira reads are bounded and Jira writes require both explicit
configuration and an explicit apply command. The metadata-only privacy
boundary is unchanged.

### Added

- Read-only Jira queue policy with injectable enhanced-JQL reads, bounded
  metadata normalization, and controller/status/Board visibility; GitHub PRs
  and gates remain authoritative when Jira is unavailable (issue #804).
- A provider-neutral work-tracker contract (`code_mower.trackerWorkItem.v1`)
  and an additive, opt-in `tracker` config block for a future Jira Cloud
  tracker. Configs that omit `tracker` are unchanged and still mean GitHub.
  No Jira network calls or writes are added by this change (issue #798).
- A read-only Jira Cloud client, fail-closed credential resolver (including
  macOS Keychain service profiles), and `doctor --adoption` checks
  (`tracker.jira.config`, `tracker.jira.credentials`, `tracker.jira.read`)
  with deterministic offline fixtures. The client uses the scoped-token API
  gateway, performs no mutation call, and keeps all diagnostics
  metadata-only (issue #800).
- Optional Jira init surface (`code-mower init --jira` and `init --tracker jira_cloud`),
  commented-out example configuration in `code-mower.example.yml`, extended
  `doctor --adoption` readiness checks (`tracker.jira.config`,
  `tracker.jira.credentials`, `tracker.jira.read`, `tracker.jira.mutations`),
  public setup documentation (`docs/jira-cloud-setup.md`), and an offline/live
  adoption rehearsal runbook (`docs/jira-adoption-rehearsal.md`). Default setup
  remains purely GitHub-based; generated workflows and default init plans are
  strictly preserved (issue #803).
- Trusted GitHub pull request and Code Mower gate milestones can be synchronized
  to an associated Jira issue through the guarded mutation layer. Association
  is explicit and transactional, untrusted authors cannot establish it, and
  GitHub remains the source of truth for pull requests and merge readiness
  (issue #802).

- A guarded, idempotent Jira mutation surface, `code-mower tracker mutate`.
  Planning is the default and performs no Jira call; a write needs both
  `tracker.jira_cloud.mutations.writes_enabled: true` and an explicit
  `--apply`. Only claim, configured transition ids, bounded templated
  comments, and one pull request remote link are possible — no delete,
  attachment, arbitrary field update, or free-form comment. Live state and
  available transitions are re-read and revalidated immediately before each
  operation rather than once per run, so a Jira automation rule that fires on
  the assignment and moves the issue's status or project cannot be written
  over from a stale snapshot; a refresh that fails, leaves the configured
  project, or resolves to a different issue id skips the remaining operations
  without another mutation. Because one operation is not one write — a
  comment claims, posts, and finalizes, and an apply ends with an advisory
  ledger `PUT` — the scope check lives at the transport boundary rather than
  in the handlers: the client is armed once after preflight with the
  validated issue reference, the immutable issue id, and the configured
  project id, and every write attempt re-reads that issue first and refuses
  unless both still match. A client that was never armed refuses every write.
  A refusal happens before the request is sent, so the pending write never
  reaches Jira, is not counted, stops the remaining mutations, and reports a
  closed reason. Scope is proven, never assumed: every such read
  requires the live project id to be present and exactly equal to the
  configured `project_id`, so an empty or unreadable project id is
  unauthorized and an unresolved one costs zero writes. Every write now gets
  one transport attempt; only reads retry automatically, so a write retry can
  never outlive the scope check that authorized its first attempt. A
  transition is blocked unless its live destination status is configured for
  the requested lifecycle category — including an edge re-pointed back onto
  the status the issue already holds, which is a non-target destination like
  any other and blocks rather than reporting success — and stable idempotency
  markers make restart or replay report already-applied instead of
  duplicating an effect.
  The two writes Jira gives no idempotency key — the comment post and the
  transition post — are attempted exactly once, so an ambiguous timeout,
  429, or 5xx can never be retried into a double apply.
  A request is authorized as a whole or not at all: if any requested
  operation is already refused, blocked, cancelled, or failed — an
  unconfigured transition category alongside an allowed comment, say — the
  apply fails closed before its first Jira read, its still-planned siblings
  are reported `skipped` with reason `aborted_before_apply`, and no partial
  write the operator never asked for reaches Jira.
  Every configuration error that gap can be read from is settled during
  planning, so preflight actually catches it: a lifecycle category holding a
  transition id but no `status_category_map` ids is refused with
  `target_status_not_configured` before any Jira request, rather than after a
  `--claim` beside it has already assigned the issue.

  Comment delivery is at most once by construction. Each comment intent
  claims its own `code-mower-comment-v1.<fingerprint>` issue property, and
  only Jira's documented 201-created answer to that `PUT` acquires the right
  to post; a 200, an existing value, or an unreadable one means another apply
  owns the comment and this run never posts. An acquire whose response is
  lost is never recovered into a right to post either: the create-or-update
  answer is what authorizes the post, a readback can only show who holds the
  claim now, and a claim carrying this attempt's own owner token is equally
  consistent with having overwritten a claim another apply already used to
  post. Because the claim is per intent
  and never evicts, two concurrent applies of one intent produce a single
  comment, and no number of comments on an issue can push an older comment's
  protection out of a bounded store. An interrupted, ambiguous, or contended
  comment is reported `unverified` for one owner reconciliation and is never
  reposted automatically. An issue that leaves scope after the claim landed
  is the same case: the post never leaves this process, and the claim is
  neither released nor replayed, so the run reports the held claim truthfully
  and every later run still refuses to post. Fingerprints are computed over the immutable Jira
  issue id rather than the caller's spelling of the key, so the same issue
  addressed by key, by lowercase key, or by id resolves to one replay
  identity, and a comment fingerprint is semantic — the closed template id
  plus the canonical pull request identity, with GitHub owner and repository
  casing folded — rather than the rendered sentence, so mixed-case spellings
  of one pull request URL claim one key and template wording can be edited
  without unprotecting comments already posted; a plan built from a key marks its fingerprints provisional and
  apply recomputes them from the live id. `write_request_count` is counted at
  the transport attempt boundary and reports every write attempt an apply
  made — including timed-out, rejected, and retried attempts — not only the
  successful calls. GitHub remains the only PR, check, and merge-gate
  authority (issue #799).

### Fixed

- Code Mower Board recognizes active supervised Muse lanes running under `muse`
  or versioned `muse-bin-*` executables without exposing raw arguments, versions,
  or private paths (issue #806).
- Antigravity audits use sandbox-compatible working paths and preserve the
  closed, metadata-only verdict contract when run headlessly (issue #811).

## v1.0.15

This release makes current-state reporting, provider credentials, release
qualification, and productivity evidence more reliable. It preserves the
supervised-pilot gate semantics, Python 3.12+ requirement, provider posture,
and metadata-only privacy boundary.

### Added

- Provider credentials can be resolved after process restarts from strict local
  profiles. Resolution is deterministic and fail closed: environment, explicit
  selector, then unambiguous discovery; insecure or ambiguous files are rejected
  without printing secrets or private paths (issue #785, PR #789).
- Release campaigns can record the linked release pull request with
  `--release-pr <number>`. Hosted result discovery now reads that one
  explicitly linked pull request alongside the campaign issue, under the
  identical trusted-author, marker schema, campaign, repository, package, and
  exact release/version checks. A hosted Cursor qualification answered on the
  linked release PR therefore completes through `release campaign watch`
  without operator `--record-result` transcription. Identical results found on
  both surfaces are deduplicated, the source surface is kept as metadata only
  (no issue or comment body text), an unreadable surface stays the retryable
  `github_poll_unavailable`, and discovery is never widened to arbitrary
  repository issues or pull requests (issue #791). When a later attempt
  supersedes a discovered result, that result's source surface is archived
  with it in the bounded metadata-only `attempt_history` instead of being
  dropped or left describing evidence the entry no longer holds, so earlier
  issue-versus-pull-request provenance stays auditable across a retry,
  redispatch, or `--record-result` recovery.
- Reviewer evidence can include blocker-scoped `reviewer_finding_outcome`
  events with explicit dispositions, stable opaque identifiers, and defensible
  fix or owner-decision linkage, without finding prose or source material
  (issue #736, PR #787).
- Deterministic `productivity_summary` events can carry normalized elapsed,
  active, queue, review, green, merge, and owner-wait observations with explicit
  coverage and provenance instead of treating unavailable measurements as zero
  (issue #738, PR #788).
- `code-mower cloud pr-outcomes` joins local builder and reviewer evidence with
  live GitHub PR metadata and reports cost coverage as complete, partial, or
  unknown, including metadata-only missing-cost source identifiers (issue #737,
  PR #790).

### Fixed

- `productivity report` now prefers live GitHub for current open-PR and gate
  state. Board history remains available for trends and quality evidence, while
  historical fallback is explicitly labeled with source, observation time, and
  provenance; `--offline` selects that fallback deliberately (issue #793,
  PR #794).

## v1.0.14

This patch corrects hosted Devin release-qualification result precedence. A
valid closed structured result is now accepted even while the session still
reports `running` / `waiting_for_user`, so a finished informational Devin
attempt is no longer recorded as owner-blocked. Explicit terminal API failures
and `waiting_for_approval` sessions still win over any structured output. It
preserves supervised pilot gate semantics, Python 3.12+, provider posture, and
the metadata-only privacy boundary.

### Fixed

- Hosted Devin polling now checks explicit terminal failure statuses first,
  then `waiting_for_approval`, then a valid structured result, before falling
  back to `waiting_for_user` owner action. A completed Devin session that
  returned the requested `code_mower.adoptionResult.v1` payload while still
  reporting an in-progress status is therefore accepted instead of being
  discarded as owner-blocked or rejected as `hosted_result_rejected`
  (PR #783).

## v1.0.13

This patch makes automatic campaign runtime selection sandbox-safe. When
`CODE_MOWER_PYTHON` is not set, Code Mower prefers a supported versioned Python
on `PATH` outside the user home before falling back to its own running
interpreter, so a pipx- or uv-contained interpreter under a denied home tree is
no longer chosen ahead of an available Homebrew/system runtime. It preserves
supervised pilot gate semantics, Python 3.12+, provider posture, and the
metadata-only privacy boundary.

### Fixed

- Release qualification now prefers a supported versioned Python on `PATH`
  outside the user home before falling back to Code Mower's running
  interpreter. A pipx- or uv-installed CLI can therefore select an available
  Homebrew/system runtime that remains readable inside Claude's strict macOS
  sandbox. Explicit `CODE_MOWER_PYTHON` overrides remain authoritative, and a
  home-contained runtime remains a supported fallback (#778, PR #779).

## v1.0.12

This patch completes the macOS Claude release-qualification fix that v1.0.11
started. The maintained provider qualification prompt no longer contradicts the
disposable workspace Code Mower already creates, and it states the existing
result timing contract explicitly. It preserves supervised pilot gate
semantics, Python 3.12+, provider posture, and the metadata-only privacy
boundary.

### Fixed

- The release-qualification prompt keeps the agent in the disposable workspace
  Code Mower already created instead of telling it to create a fresh temporary
  directory of its own. The old wording ("qualify ... in a disposable
  environment you create", "do all work inside a fresh temporary directory")
  conflicted with the maintained macOS Claude strict sandbox, whose allowed
  workspace is the one Code Mower prepared, so a real macOS Claude campaign
  could be pushed outside it. The prompt now says the workspace already exists
  and that the agent must not create or change into another temporary
  directory. Every other instruction is unchanged: no reading or modifying an
  existing checkout, home directory, credential file, or secret-bearing
  environment variable, and no printing of secrets, tokens, paths, commands, or
  raw logs. See
  [macOS Claude sandbox certificate path](docs/release-qualification.md#macos-claude-sandbox-certificate-path)
  (#769, PR #775).
- The qualification prompt now states the `code_mower.adoptionResult.v1` timing
  contract that a result's total `elapsed_seconds` is the sum of its step
  `elapsed_seconds` values, within one second for rounding, so a provider does
  not report a total that contradicts its own steps. The closed result schema,
  outcome derivation from step statuses, and the metadata-only upload boundary
  are unchanged (#769, PR #775).

## v1.0.11

This patch hardens release qualification. Canonical hosted Devin campaigns move
onto the bounded, pollable Devin Sessions API v3 transport, and macOS Claude
qualification can cold-install an exact PyPI release again without weakening
the maintained strict sandbox. It preserves supervised pilot gate semantics,
Python 3.12+, and the metadata-only privacy boundary.

### Changed

- Canonical hosted Devin release campaigns dispatch through the Devin Sessions
  API v3 instead of a GitHub issue comment. The API call is the execution
  trigger, and it requires a service-user `DEVIN_API_KEY` with the
  `UseDevinSessions` and `ViewOrgSessions` organization permissions, the opaque
  `org-*` `DEVIN_ORG_ID`, and the exact `OWNER/REPO` target acknowledged in
  `CODE_MOWER_DEVIN_REPOSITORIES`. Matching is against the full slug, so a
  same-name personal fork does not satisfy an organization repository target,
  and `DEVIN_ORG_ID` is not a GitHub owner name. Credentials are read but never
  printed or persisted. A dispatch is bounded and pollable: a resume
  (`--resume` or `watch`) polls the stored session id and never creates another
  paid session, and `--retry-provider devin --apply` creates a new session only
  after the prior session is known terminal or its one-hour response deadline
  has expired, so an active or owner-blocked session is polled but never
  duplicated. `--issue` becomes optional audit evidence for this lane rather
  than the trigger; Cursor Cloud Agent keeps the issue-comment transport and its
  own five-check profile. An informational Devin attempt that stays active but
  cannot be completed can be closed out with `release campaign dispose`, which
  records a terminal, metadata-only disposition without inventing a result or
  contacting Devin again. See
  [Devin Setup](docs/release-qualification.md#devin-setup) (#770, PR #771).

### Fixed

- macOS Claude release campaigns can cold-install an exact PyPI release again
  inside the maintained strict sandbox. Claude Code's macOS sandbox denies the
  Security.framework call pip's default platform trust store makes
  (`OSStatus -26276`), so a macOS Claude qualification prompt now runs pip with
  its TLS-verifying legacy (certifi) certificate path and no inherited pip
  configuration. Certificate verification stays enabled -- no trusted-host
  option, no disabled TLS, no unsandboxed command -- and the sandbox, domain
  allowlist, home denials, and disabled escape hatch are unchanged. Linux
  Claude runs and every other provider keep pip's default certificate path. A
  certificate failure that survives this path always classifies as a `network`
  package-install failure, never `sandbox_permission` and never
  `package_index`; a non-certificate index response such as a 404 still
  classifies as `package_index`. See
  [macOS Claude sandbox certificate path](docs/release-qualification.md#macos-claude-sandbox-certificate-path)
  (#769, PR #772).

## v1.0.10

This patch makes local builder lanes deliverable and recoverable, simplifies
the first run, and publishes the 20-sample provider calibration scorecard. It
preserves supervised pilot gate semantics, Python 3.12+, and the metadata-only
privacy boundary.

### Added

- `code-mower lane-delivery` gives the local builder runner a provider-neutral
  delivery and recovery contract: delivery is classified from a validated
  issue/PR/head transition or a bounded `no_change`/`owner_action` outcome the
  runner validates itself, the wall-clock cap does not exempt a run from that
  classification, snapshot lookups fail closed instead of recording an empty
  value a comparison would read as delivery, providers run in their own process
  group that is terminated and reaped on timeout, interruption, and overflow,
  and an explicit orchestrator handoff (source lane, destination lane, target
  PR, expected head) is the only way to write a PR branch owned by another lane.
  A handoff only authorizes a branch the named source lane actually owns, and a
  bounded outcome only counts with a non-empty one-line summary. The cap is a
  clock, not a verdict: a run the supervisor stopped is judged on the transition
  it left behind, so work pushed before the cap fired still counts and a cap
  that produced nothing still does not, and one that produced nothing exits `3`
  rather than the supervisor's own `124`/`125`/`130`, which would report a cap
  as a provider failure. Only a provider that ended itself keeps its exit code.
  A bounded outcome is an alternative to delivery, never an addition to one: the
  runner reads the transition (`lane-delivery transition`, the comparison
  `classify` makes) before it writes anything to the target and brokers a
  declaration only when it observed no new pull request and no advanced head, so
  a provider that both declared and pushed cannot leave an owner-blocked pull
  request next to a comment saying nothing changed.
- Each local builder run records a metadata-only delivery outcome for Board and
  productivity reporting: provider exit, delivery transition, handoff, elapsed
  time, and intervention count.
- `CODE_MOWER_LANE_DELIVERY_CMD` pins which `lane-delivery` the Mac lane runner
  uses, ahead of this source checkout and any installed `code-mower`. It names
  one executable path, like the runner's other command overrides, so a pinned
  path containing a space is not truncated; pin a wrapper script to supply
  extra arguments.
- A first-class local Devin CLI provider contract, a maintained
  release-qualification adapter, a supervised builder lane with self-hosted
  runner support, and an informational reviewer lane (#746, PRs #747, #748,
  #749, #750).
- `code-mower participants` and host-led session briefs make reviewer and
  builder selection explicit for a session instead of implied by config
  (#756).
- `docs/provider-calibration-scorecard.md` publishes the 20-sample builder
  corpus: five bounded real issues each for Cursor, Muse, Antigravity, and
  Devin, with comparable aggregates, limitations, and role recommendations. It
  promotes no provider to reviewer merge authority (#765).

### Changed

- A supervised provider's own exit ends the run even when a background
  descendant still holds its stdout open. The supervisor drains what is in
  flight, then terminates and reaps the group, instead of waiting out the lane
  timeout behind a lingering transport and reporting a timeout for a provider
  that finished.
- Provider prompts assembled by the Mac lane runner are scanned and rejected if
  they would send a provider looking for token files, credential-helper output,
  or other auth material. The runner brokers the comments and labels the
  contract needs.
- First-run defaults and guidance are simpler: `init --easy` and `next-steps`
  present one recommended path with executable commands instead of a wide
  provider menu (#755).
- Mac lane runner builder prompts require issue-linked pull request delivery, so
  a run is judged from the pull request's GitHub closing-issue reference rather
  than a bare mention (#763).

### Fixed

- Package-install rehearsal omits empty optional pip flags instead of passing
  an empty argument to `pip install` (#740).
- Bounded hosted campaign result rejection reasons are surfaced in status and
  watch output, so a rejected result is distinguishable from a missing one
  (#741).
- The Codex campaign adapter compiles an API-compatible structured-output
  schema, which the API previously rejected before generation (#739).
- The Mac lane runner accepts empty optional provider extra flags under
  `set -u` instead of aborting the run (#753).

## v1.0.9

This patch makes the release-qualification loop resilient and explicit about
which provider evidence decides campaign completion. It preserves supervised
pilot gate semantics, Python 3.12+, and the metadata-only privacy boundary.

### Added

- Package-install qualification records a closed failure phase, reason, and
  bounded remediation without retaining raw command output (#727).
- Release campaigns accept an explicit required-provider subset and carry the
  resulting required or informational posture through status, watch, Board,
  hosted dispatch markers, and opt-in adoption events (#730).

### Changed

- Informational provider failures remain visible but no longer block a campaign
  after every required provider has produced passing evidence. Campaigns that
  omit the new option retain the prior all-required behavior (#730).

### Fixed

- Prevent Board status cache from remaining stuck in `refresh_in_progress` after
  abnormal background thread exits or abandoned refreshes by safely recovering
  into bounded retry backoff (#728).

## v1.0.8

This patch closes trust gaps found while dogfooding the multi-provider release
campaign. It preserves supervised-pilot gate semantics, Python 3.12+, and the
metadata-only privacy boundary.

### Added

- Local campaign adapters prove that the requested Python 3.12+ runtime ran the
  candidate and that the expected closed result artifact was produced (#710).
- Release qualification accepts an explicit, closed TestPyPI package source so
  the exact candidate can be installed before production publication (#713).
- Hosted Cursor Cloud Agent and Devin profiles require five explicit readiness
  checks for dispatch and result transport before an applied campaign can start
  (#718).

### Changed

- Campaign retries retain ordered attempt chronology and terminal failure
  evidence, making timeout and retry behavior auditable without raw output
  (#711).
- Campaign discovery uses a metadata-only user index so status, watch, upload,
  and Board continue to find campaigns after a checkout or worktree changes
  (#712).
- Cursor Cloud Agent is the builder identity; Cursor BugBot and Grok Bot remain
  reviewer identities, preventing hosted builder results from being attributed
  to the review lane (#717).
- Antigravity campaigns require an explicit project identity and isolate each
  execution without relying on ambient IDE state (#721).

### Fixed

- Codex and Claude audit transport preserves a valid verdict when a
  metadata-only P3 finding uses line 0; blocking findings still require an
  actionable source line (#681).

## v1.0.7

This patch hardens multi-provider release qualification using findings from the
first applied v1.0.6 campaign. It preserves supervised-pilot gate semantics,
Python 3.12+, and the metadata-only privacy boundary.

### Added

- Adoption doctor probes isolated authentication readiness for maintained local
  adapters when a provider offers a safe, bounded login-status command. Known
  logged-out states become owner actions; unsupported or indeterminate probes
  remain non-blocking and never expose auth output or local paths (#699).
- Hosted Cursor/Grok Bot and Devin campaign cards expose transport verification
  and bounded response deadlines before dispatch, with manual fallback instead
  of automatic duplicate paid retries when a provider stays silent (#701).

### Changed

- Board projects checkpointed local adapters as running only inside their
  effective timeout, then presents coherent stale retry guidance at card,
  campaign, and top-level scope without mutating persisted campaign state
  (#698).
- Adoption-result validation enforces bounded timestamps, a stable built-in
  step taxonomy with namespaced extensions, explicit overhead, coherent timing
  totals, and zero owner actions for passing results (#700).

### Fixed

- Isolated Codex campaign execution preserves the real OS home needed for macOS
  keychain discovery while keeping provider configuration and state isolated in
  `CODEX_HOME` (#696, PR #697).

## v1.0.6

This patch completes the multi-provider release-qualification operator loop.
It preserves the supervised-pilot gate semantics and metadata-only privacy
boundary while replacing manual prompt relays with maintained local adapters,
bounded hosted dispatch, watch, upload, and readiness diagnostics.

### Added

- Maintained release-campaign adapters for Codex, Claude, Antigravity, and Muse,
  with isolated provider homes, bounded execution, closed result validation,
  and no persisted raw provider output (#683, #691).
- Safe hosted qualification profiles for Cursor/Grok Bot and Devin, including
  idempotent dispatch markers, trusted result polling, explicit retries, and
  fail-closed outage behavior (#684, #688).
- `code-mower release campaign watch` polls local and hosted providers until
  completion, timeout, or a genuine owner action while preserving read-only,
  bounded watch behavior (#686, #692).
- `code-mower release campaign upload` previews a closed metadata-only bundle by
  default and requires explicit confirmation before CodeMower.com upload (#685,
  #689).
- `code-mower doctor --adoption` now reports campaign adapter, hosted credential,
  storage, cloud-profile, Board, and aggregate preview readiness across the six
  supported qualification providers (#687, #690).

### Changed

- Campaign state handling now shares bounded cross-platform locks, atomic
  persistence, exact campaign identity, and the same cloud-token resolver used
  by upload commands.

## v1.0.5

This patch makes release qualification a repeatable, visible, metadata-only
operation across Code Mower's supported provider environments. It preserves
gate semantics and keeps operational qualification separate from builder and
reviewer quality evidence.

### Added

- `code-mower release qualify` installs an exact package in an isolated
  environment and records a closed, path-free `code_mower.adoptionResult.v1`
  result for install, doctor, lane-status, and Board checks (#669, #672).
- `code-mower release campaign` coordinates local and hosted providers with
  fail-closed adapters, trusted result polling, idempotent resume/retry,
  cross-platform locking, atomic state, and live Board campaign cards (#670,
  #675).
- The additive `adoption_run` cloud event carries categorical outcomes,
  provenance coverage, counts, and timings without source, diffs, transcripts,
  issue text, raw output, auth output, local paths, or secrets (#671, #674).
- CodeMower.com aggregates adoption runs by release and provider while remaining
  backward-compatible with uploads that omit the new event type (dashboard
  PR #178).

### Changed

- Public release-qualification and contributor documentation now explains the
  operational evidence boundary and uses a working clean-clone command (#677,
  #678).

## v1.0.4

This patch tightens the supervised-pilot install, diagnostics, and generated
workflow surface without changing gate semantics or the metadata-only privacy
boundary.

### Changed

- The standalone-wrapper reinstall test now uses a deterministic local,
  standard-library-only build backend and proves that its offline fixture does
  not invoke pip or a package index (#656).
- Setup-drift output identifies packaged versus explicitly selected
  configuration, and hosted-agent posture guidance appears once before
  provider-specific warning detail (#656).
- Generated workflows that receive `DISPATCH_TOKEN` use trusted default-branch
  definitions through `pull_request_target`, retain the same-repository guard,
  and never check out pull-request code (#654).
- The tagged installation, upgrade, hosted-agent, CLI, link, and privacy flows
  were audited at the release baseline, with 172 local Markdown targets and
  anchors checked successfully (#657).

## v1.0.3

This patch is the confidence-polish release for experienced senior engineers
adopting the v1 supervised pilot. It preserves gate semantics and the
metadata-only privacy boundary while making Board operation and first-use
diagnostics faster, safer, and clearer.

### Changed

- Board `/api/status` now uses a stale-while-refresh cache, returning a safe
  warming payload on cold start and millisecond-fast cached responses while a
  single background refresh updates GitHub and local state (#643).
- Adoption diagnostics now identify packaged versus explicit configuration,
  productivity evidence reports local coverage honestly, and stale local agent
  cards can be pruned through an explicit confirmed command (#644).
- Board stop and stale-card pruning now defend against PID reuse, symlinked
  adapter directories, malformed PID values, partial cleanup failures, and
  exception-content leakage (#644).
- Public configuration, security posture, contributor-facing docs, and the
  metadata-only privacy contract were reviewed and normalized for an OSS
  checkout without embedding maintainer-specific identity (#645).

## v1.0.2

This patch hardens first-user and release-smoke ergonomics after the v1.0.1
adoption round. It keeps gate semantics, dashboard schemas, and the
metadata-only privacy boundary unchanged.

### Changed

- `migration package-install-rehearsal` now disables pip cache and retries
  package-index installs after `--allow-package-index`, reducing false release
  blockers while PyPI/TestPyPI finishes fresh-package propagation (#635).
- Adoption-polish diagnostics now give clearer cwd/config guidance for
  `doctor` and `init`, label legacy Board listeners as restart recommended,
  include both Board history capture paths in empty productivity reports, make
  hosted-agent `uv tool install` first-class in quickstart, and accept
  `controller run --dry-run` as an explicit dry-run alias (#637).

## v1.0.1

This patch adds local and hosted productivity intelligence to the v1.0
supervised-pilot release while keeping gate semantics and the metadata-only
privacy boundary unchanged.

### Added

- `productivity_summary` is now part of the cloud data contract, and
  `code-mower productivity report --repo OWNER/REPO` summarizes local Board
  history, reviewer-spend rows, and optional aggregate productivity events
  (#613, #614).
- Board status now embeds a compact productivity summary and provider
  scorecards so operators can see reviewer activity, spend/latency, blocked
  findings, and promotion evidence from the local loop (#614, #616).
- CodeMower.com has a protected productivity dashboard for the same
  metadata-only event shape, with the server remaining backward-compatible with
  earlier beta uploads (#615).
- `code-mower board list` and `code-mower board stop` provide safe
  multi-instance Board administration after upgrades or parallel agent sessions
  (#617).
- v1.0.1 release notes and an effectiveness assessment now record the
  productivity, quality, cost, provider-readiness, and measurement limits for
  the dogfood loop (#618).

## v1.0.0

This release is the supervised autonomous pilot baseline. It is ready for
senior engineers and agent operators to install from PyPI, wire into one
repository, run visible builder/reviewer lanes, and make evidence-based
promotion decisions while keeping human or trusted-orchestrator supervision.

### Added

- Supervised controller dry-runs summarize lane state, merge posture, and the
  policy decision without mutating the repository.
- `doctor --supervised-pilot`, `--manual-pilot`, and `--promoted-pilot` make
  adoption posture explicit and classify promotion todos separately from
  ordinary warnings.
- Board surfaces the supervised-pilot snapshot locally, including next actions,
  owner actions, lane health, package/serving-version status, and optional
  metadata-only agent cards.
- CodeMower.com can receive metadata-only supervised Board snapshot events, and
  provider-diversity fixtures cover Claude Code, Codex, Cursor/Grok Bot,
  Antigravity, Muse, Devin, Gitar, and CodeRabbit-style evidence.
- The universal orchestrator prompt pack gives supported builders and reviewers
  the same install, upgrade, privacy, and reporting path.

## v0.9.4-beta.1

This beta is the final pre-announcement hardening pass for the v0.9 line. It
keeps the privacy boundary, gate semantics, and generated workflow names
unchanged while tightening the first-run, upgrade, and dogfood paths.

### Changed

- Added a root `code-mower.yml` dogfood config for the Code Mower repository so
  local checks and release workflows exercise a real adopter-style config
  instead of packaged starter defaults (#590).
- `doctor --adoption` now reports owner actions separately from ordinary
  warnings in text and JSON output, while preserving stricter non-adoption
  reviewer-gate failures (#602).
- `code-mower migration setup-drift --repo-path .` now always reports
  standalone pin posture and warns when existing builder/dispatch files are
  present but `--builders` was omitted, including Codex, Claude, Cursor, and
  self-hosted Mac runner hints (#603).
- Adoption docs and the orchestrator prompt pack now point cold agents at the
  same-tag install and upgrade docs, hosted-agent doctor postures, and Board
  `/api/status` restart diagnostics (#604).
- Release notes call out the experimental Muse CLI lane (`muse_cli`,
  `builder:muse`, `needs-muse-audit`) as calibration-only until repository
  evidence supports promotion.

## v0.9.3-beta.1

This beta is a small confidence-polish release after the v0.9.2 adoption pass.
It tightens first-run and upgrade diagnostics without changing the privacy
boundary, gate semantics, or generated workflow names.

### Changed

- `doctor --adoption` can now verify packaged-starter review-hygiene workflow
  paths against the current repository checkout. Missing workflows remain a
  warning in starter mode, while real repository configs still fail when a
  required clear-stale workflow is absent (#588).
- `code-mower lanes status --repo OWNER/REPO` now promotes the selected
  PR-specific `next_detail` into the top-level text and JSON summary so pasted
  operator updates include the stale audit/gate requeue detail without expanding
  each PR (#591).
- The local Board now reports the Code Mower version currently serving the
  browser page and shows a restart hint when a newer installed package version
  is available (#591).
- `doctor --adoption` now gives a plainer posture hint for hosted/orchestrator
  machines, and trusted audit-author variable probes report failed GitHub reads
  as `not_confirmed` instead of implying confirmed missing configuration (#593).
- `code-mower migration setup-drift --repo-path .` now includes a read-only
  standalone pin summary so existing repos can see when
  `tools/code_mower_standalone_pin.env` points at a different Code Mower ref
  than the currently running package (#595).

## v0.9.2-beta.1

This beta is a small announcement-hardening cleanup after v0.9.1. It removes
the retired third-party observe bridge, keeps dispatch-token expiry metadata
from blocking otherwise configured adopters, and makes stale audit waits easier
to act on from `lanes status` and Board.

### Changed

- The native Board is now the only local visibility surface; the retired
  third-party observe bridge, its port probing, and its legacy JSON alias were
  removed (#579, #580).
- `doctor --adoption --repo OWNER/REPO` treats missing, placeholder, malformed,
  or expired `DISPATCH_TOKEN_EXPIRES_AT` metadata as a warning once the
  `DISPATCH_TOKEN` secret exists; missing dispatch secrets still fail in
  reviewer-gate posture, and `never` is accepted for intentionally
  non-expiring tokens (#582, #583).
- `code-mower lanes status --repo OWNER/REPO` now reports stale
  `needs-*-audit` waits as a requeue action with a short runner/dispatcher
  detail, and stale pending gate waits surface a `rerun stale gate` headline
  while preserving the paste-safe gate rerun command (#581, #584).

## v0.6.0-beta.3

This beta focuses on cold-adoption hardening from the first real v0.6
rehearsals: clearer setup state, fewer first-PR surprises, safer manual gate
reruns, and a copy-pasteable prompt pack for agent orchestrators.

### Added

- `doctor --adoption --repo OWNER/REPO` now targets the real repository during
  first setup and reports repo/config mismatch clearly (#479).
- `init --easy --apply` now emits an editable `code-mower.yml` alongside the
  generated workflows so owner login, decision authorities, and trusted audit
  authors are visible before the first setup PR (#481).
- `code-mower lanes status --repo OWNER/REPO` now includes the current PR head
  SHA and a copy-pasteable `code-mower-gate.yml` workflow dispatch command when
  a PR needs a manual gate recompute (#487).
- `docs/orchestrator-prompt-pack.md` gives early adopters prompts for Claude
  Code orchestration, builder handoffs, reviewer handoffs, and owner status
  snapshots while preserving single-writer and metadata-only boundaries (#489).

### Changed

- Generated GitHub workflow templates, package fallback builders, and
  Code Mower-owned checked-in workflows now use the pinned `actions/checkout`
  v7.0.1 commit SHA; release hygiene guards reject the previous v6 pin or
  mutable checkout tags returning to these surfaces (#476).
- Generated smoke tests now avoid writing Python bytecode caches into the first
  setup PR workspace (#483).
- Generated Claude and Codex audit wrappers now use the installed `code-mower`
  CLI while the standalone pin file is still a placeholder, with explicit
  standalone override behavior preserved (#485).
- Pilot auto-merge doctor remediation now points to lane-promotion policy and
  treats disabled auto-merge as expected until a lane is promoted (#487).

## v0.6.0-beta.2

This beta hardens optional CodeMower.com uploads for first-week adopters by
making local cloud token setup survive shell and app restarts.

### Changed

- `code-mower cloud setup` now records the just-written token file as the current
  local cloud profile, and upload-style cloud commands can resolve the token from
  live env, an explicit token file, an install-id profile, the current profile,
  or one unambiguous stored profile (#474).
- `cloud doctor` reports token-profile ambiguity or malformed stored profiles
  without printing token values, and every network upload path still requires
  explicit `--yes` before sending metadata (#474).

## v0.6.0-beta.1

This beta finishes the v0.6 provider-contract hardening workstream and makes
the cold-adopter loop clearer: install, preflight, observe active lanes, run
manual reviewer gates, calibrate before promotion, and optionally upload
metadata-only evidence to CodeMower.com.

### Added

- `code-mower lanes status --repo OWNER/REPO` gives operators one concise,
  read-only snapshot of active PR lanes, labels/checks, recent Code Mower
  workflows, gate alerts, local Board listeners, likely local lane processes,
  and the next action (#470, #471).
- `code-mower builder-experiment run` records source-free authoring-run
  metadata around an explicit local command, including timing, status,
  branch/PR, command hash, and builder provenance (#458, #459).
- `code-mower providers antigravity-sdk-probe` adds an optional metadata-only
  SDK readiness probe for future Antigravity SDK work without calling auth or a
  model by default (#456, #457).

### Changed

- Provider output parsing is fixture-locked, schema-validated, and backed by
  incremental `code_mower.provider_runners` helpers for comments, exit codes,
  worktrees, PR metadata, subprocess handling, and verdict artifacts (#442,
  #444, #445, #447).
- Static checks are stricter in low-noise areas while keeping the beta package
  lightweight (#449).
- Antigravity CLI stays manual/informational, with clearer lane identity,
  doctor/auth posture, and provenance separation from Gemini CLI (#451, #453).
- Builder-run upload mapping now accepts local `authoringRun` artifacts as
  normalized metadata-only `builder_run` cloud events (#468, #469).
- README, quickstart, build-loop, release, and rollout docs now describe the
  v0.6 adoption path, lane-status command, safe GitHub Markdown posting, and
  release procedure consistently (#467, #470, #472).

## v0.5.0-beta.52

This beta packages the adoption-readiness work from the build-loop dogfood:
merge-gate diagnostics, preflight hard-fails, self-hosted runner guidance,
builder-loop templates, and refreshed first-user docs.

### Changed

- Merge-gate handling now fixes in-flight audit terminal runs and adds
  diagnostics for status-source behavior, closing the stale gate issue found in
  #404 (#412).
- Audit budgets and generated diff limits are now size-aware, giving larger
  reviews bounded but more realistic reviewer capacity (#414, #416).
- `doctor --preflight` now hard-fails missing human-token posture, incorrect
  branch-protection source binding, and disabled `allow_auto_merge` setup
  before a repository depends on the generated gate (#417).
- Self-hosted Mac runner setup now has a dedicated guide and `doctor --runner`
  coverage for runner labels, LaunchAgent health, and generated workflow
  readiness (#419).
- Audit decision markers are authority-gated, and the provider registry
  delivery path no longer leaks registry context into Codex review prompts
  (#418, #424).
- `init --builders` now ships build-loop workflow templates and a lane runner
  for builder dispatch and follow-up work (#420).
- Getting-started docs are restructured around reviewer-gate and build-loop
  paths, including an orchestrator worked example (#425).
- Announcement and early-adopter docs were cleaned up for the beta.52 public
  baseline (#421).

## v0.5.0-beta.51

This beta carries the merge-gate status-source fixes found while dogfooding
beta.50 on Bridge Pro, plus generated dispatcher backoff for GitHub API rate
limits.

### Changed

- Generated `code-mower-gate.yml` now keeps the merge signal as the
  `code-mower/gate` commit status while using a distinct GitHub Actions job
  name, so branch protection can require the status from Any source without a
  competing Actions check-run (#399, #400).
- Doctor, init, and setup docs now call out the required branch-protection
  source binding: `code-mower/gate` should use `checks[].app_id: null`, not the
  GitHub Actions app binding (`15368`) (#400).
- Generated agent-labeler and fix-round dispatch templates detect GitHub API
  rate-limit responses, validate reset timestamps, back off briefly when
  possible, and otherwise exit cleanly so a later event can retry (#400).
- Setup docs now require a pre-announced owner/admin bypass when GitHub
  incidents prevent the normal gate from completing (#400).

## v0.5.0-beta.50

This beta lands the #391 follow-up from the Bridge Pro merge-gate dogfood,
separating owner-bound work from lane capacity while tightening generated
workflow liveness, fix-round, token, escalation, and provider-scaffold
guardrails.

### Added

- Owner-bound tasks can stay visible without consuming lane WIP, and stale WIP
  diagnostics now distinguish active builder capacity from physical owner work
  (#385).
- Lane liveness checks report stalled, missing, or unhealthy reviewer/builder
  lanes from metadata-only GitHub workflow state (#386).
- Generated templates include fix-round dispatch and agent-PR auto-labeling
  support for the review loop (#387).
- Setup and doctor guidance now make the required human GitHub token posture
  explicit before repositories depend on hosted builders or merge automation
  (#388).
- Owner-decision escalation separates raw owner notifications from triaged
  owner decisions in generated owner-surface templates and status reports
  (#389).
- Provider-integration prompts now guard against sandbox/live shared-namespace
  mistakes in commerce-style scaffolds, requiring environment-explicit,
  read-before-create, idempotent setup (#390).

## v0.5.0-beta.49

This beta carries the generated gate fixes found immediately after beta.48
landed in Bridge Pro.

### Changed

- Generated `code-mower-gate.yml` preserves the `code-mower/gate` job display
  name for repositories that require the GitHub Actions check-run (#368).
- Generated `code-mower-gate.yml` treats GitHub auto-merge enablement as an
  optional post-green action, so a token permission denial logs a notice without
  failing an otherwise green gate (#370).

## v0.5.0-beta.48

This beta closes the same-head audit race found while dogfooding Code Mower as
the Bridge Pro merge gate.

### Changed

- Generated `local-cli-audit.yml` now scopes concurrency by workflow, PR,
  current head SHA, and lane, with `cancel-in-progress: true` so superseded
  same-head audit jobs cannot post late contradictory verdicts (#365).
- Generated `code-mower-gate.yml` now reports `pending` while a required
  current-head audit run is queued or in progress, re-checks after the local
  audit workflow completes, and lets the newest attested same-head verdict win
  when deciding whether a lane is green or blocked (#365).
- The gate posts a metadata-only history-rewrite warning when a previously
  attested head is no longer an ancestor of the PR head, and docs now spell out
  the single-writer PR branch rule plus `--force-with-lease` posture (#365).
- The reusable gate-health workflow template, command, and docs are included in
  the beta line for product repos that need stalled-audit and runner-health
  escalation (#337).

## v0.5.0-beta.47

This beta carries the local-audit runner and generated-workflow hardening found
while dogfooding Code Mower as the Bridge Pro merge gate.

### Changed

- Codex and Claude `UNKNOWN`/`STALE` audit comments now include
  machine-readable requeue markers, and gate-health prefers the latest marker
  when deciding whether an audit lane is still actionable (#336).
- The macOS runner LaunchAgent doctor handles unavailable home-directory
  lookups as a warning instead of crashing the check (#336).
- Generated `local-cli-audit.yml` keeps `${{ runner.temp }}` in step-level
  environment only, avoiding invalid job-level `runner` context use (#358).
- CI now actionlints every easy-mode generated workflow with self-hosted runner
  labels configured, and package guards catch generated workflow templates that
  reintroduce job-level `runner` context (#358).
- Doctor and gate-health now flag failed local-audit workflow runs with no jobs
  as likely workflow syntax/context failures, while avoiding cancelled-run
  false positives and keeping recent workflow-run sampling bounded (#358).

## v0.5.0-beta.46

This beta carries generated GitHub workflow fixes needed by product repos that
use Code Mower as a merge gate with owner override and stale-audit cleanup.

### Changed

- Generated `code-mower-gate.yml` keeps owner-only `gate:override` support,
  including non-owner failure and owner-applied success paths.
- Generated stale-audit cleanup workflow concurrency is now lane-specific, so
  Codex and Claude cleanup jobs cannot cancel each other on the same PR.
- GitHub setup docs now call out the owner-only override posture and stale
  cleanup concurrency behavior.

## v0.5.0-beta.45

This beta carries the audit-duration telemetry needed by product repos that use
Code Mower as a merge gate and upload reviewer-run evidence to CodeMower.com.

### Changed

- Codex and Claude audit verdict artifacts now include bounded
  `duration_seconds` metadata for current-head PASS/BLOCKED/UNKNOWN/STALE runs.
- Cloud reviewer-run export maps verdict artifact durations into
  `duration_seconds_total`, so CodeMower.com can report lane latency without
  storing review bodies, diffs, or transcripts.

## v0.5.0-beta.44

This beta fixes the fixture-verdict leak found during the beta.43 release gate
before downstream Bridge Pro pins move again.

### Changed

- Codex and Claude audit wrappers now isolate pytest/runtime fixture output:
  pytest-only quarantines never post to GitHub, while non-test structured
  fixture verdicts post a visible `UNKNOWN` requeue trailer and keep their
  local artifacts quarantined (#339, #341).
- Reviewer-run export and calibration auto-discovery now ignore fixture-shaped
  or quarantined verdict artifacts/comments so test output cannot become cloud
  dashboard or calibration evidence (#339, #341).
- Test runs now isolate `HOME`, `XDG_CACHE_HOME`, audit artifact directories,
  GitHub tokens, and non-local network access; the real audit cache guard fails
  on fixture-shaped mutations without tripping over concurrent legitimate
  runner audits on the shared machine (#339, #341).

## v0.5.0-beta.43

This beta fixes a Claude audit merge-gate safety issue found while dogfooding
the beta.42 local-audit uploads.

### Changed

- Claude audit now rejects schema-placeholder structured verdicts, blocker
  findings that cite files outside the PR diff, and implausibly short blocked
  verdict bodies before a result can become a label-bearing comment (#338,
  #340).
- Guardrail rejections retry Claude once with a corrective trusted instruction;
  a second unusable result becomes `UNKNOWN` with the requeue trailer instead of
  a merge-gating blocked label (#338, #340).
- Saved Claude verdict artifacts now get a local-only raw CLI output sidecar and
  backfill `posted_comment_url` after a successful GitHub comment POST (#338,
  #340).

## v0.5.0-beta.42

This beta lands the post-beta.41 gate hardening from epic #302 so hosted
builders and local reviewer lanes can keep Code Mower as a trusted merge gate.

### Added

- Local audit workflows can auto-ingest verdict, spend, and work-order metadata
  when `CODE_MOWER_CLOUD_TOKEN` is configured, while preserving the existing
  metadata-only cloud data contract (#330, #331).
- `cloud reviewer-runs` now supports incremental offset uploads for local audit
  artifacts (#330, #331).
- Generated local audit workflows include the gate-health support path learned
  from self-hosted runner dogfood (#317, #318).

### Changed

- Audit-run attestation now fails closed for `github-actions[bot]` results and
  is shared by the gate, gate-health, and labeler paths (#332, #333, #334,
  #335).
- Local PR audit dispatch skips the PR-head fetch when the checkout is already
  at the requested head SHA (#315, #316).
- Release automation uses the updated PyPI publish action dependency (#285).

## v0.5.0-beta.41

This beta lands the Code Mower dogfood improvements from epic #302 so Bridge
Pro can use Code Mower as the merge gate for three AI builder lanes.

### Added

- Generated workflows now support the Code Mower merge gate as a commit status,
  auto-merge enablement, author-lane exclusion, builder identity mapping,
  self-hosted local audit dispatch, owner escalation, and multi-repo
  `init --add-repo` rollout (#291, #292, #293, #300, #301).
- Reviewer spend/latency capture, automatic builder provenance, plan-conformance
  audit context, over-generation guardrails, and per-lane audit-comment
  attribution now have metadata-only OSS contracts and tests (#294, #295, #296,
  #297, #298).

### Changed

- Labeler, clear-stale, cleanup, and runner documentation now match the pinned
  wrapper flags, pull-request label permissions, and configured merge posture
  used during Bridge Pro dogfood (#290, #299).
- `docs/cloud-data-contract.md` documents the new optional upload fields while
  keeping CodeMower.com backward-compatible with beta.40 metadata uploads.

## v0.5.0-beta.39

This beta hardens the Grok Build reviewer lane after the first Bridge Pro
dogfood run showed that one-turn headless audits can stop before returning
structured verdict JSON.

### Changed

- `code-mower grok-build` now uses a configurable PR-audit turn budget with a
  default of four turns instead of hardcoding a one-turn run.
- The runner records the selected Grok turn budget in diagnostics so
  CodeMower.com and local artifacts can explain parse/turn-budget failures.
- A regression test now verifies the default and custom Grok turn budget passed
  to the local CLI.

## v0.5.0-beta.38

This beta adds Grok Build as an optional Code Mower reviewer lane.

### Added

- `code-mower grok-build` runs Grok Build as an informational/manual PR audit
  lane with structured verdict parsing and provider provenance capture.
- `grok_build` provider templates, lane labels, doctor provenance checks, and
  calibration planning support are now included in the packaged OSS defaults.
- Provider setup docs now cover Grok Build local OAuth, xAI key alternatives,
  model provenance env vars, and the trusted-local `GROK_BUILD_USE_AMBIENT_HOME`
  opt-in.

## v0.5.0-beta.32

This beta adds full issue-to-delivery lineage capture for the planning workflow.

### Added

- `code-mower work-order attach-delivery` updates a work-order cloud-event
  sidecar with source-free PR, reviewer-check, and merge metadata.
- `--from-github` can read PR URL/state/merge evidence and reviewer-like check
  names/statuses through `gh pr view`, while filtering ordinary CI checks.
- Planning, quickstart, and cloud-data-contract docs now show the full
  `issue -> plan -> work order -> PR -> reviewer checks -> merge` path.

## v0.5.0-beta.4

This beta fixes an installed-package Codex audit regression found while
dogfooding `v0.5.0-beta.3` against CodeMower.com.

### Changed

- Codex structured-output transport steps now pass `--skip-git-repo-check`
  so installed `code-mower codex-audit` and `code-mower
  codex-audit-schema-smoke` can run schema conversion from package context
  while the actual PR review remains anchored in the target repository.
- Codex CLI preflight now checks for the `--skip-git-repo-check` capability
  explicitly, producing a direct setup error instead of a later UNKNOWN audit
  verdict when the CLI is too old.

## v0.5.0-beta.3

This beta adds a small but important reliability helper for Claude Code CLI
auth drift during local dogfood and early-adopter setup.

### Changed

- Added `code-mower claude-bounce`, a guided helper that runs a real Claude
  smoke prompt, clears cached Claude sessions, opens the local Claude config
  folder, and gives explicit next steps when `claude auth status` says logged
  in but actual prompt requests return `401` or other credential failures.
- Claude audit preflight now shares the same environment/auth detection helper
  used by doctor and bounce diagnostics, reducing divergent remediation advice.
- Provider setup docs and troubleshooting now point users to the prompt-level
  Claude smoke test instead of trusting auth-status output alone.

## v0.5.0-beta.2

This beta tightens the first-user rehearsal path after a real external-repo
install exposed a Python command-resolution sharp edge.

### Changed

- `migration package-install-rehearsal --python python3.12` now resolves
  command-style Python names through `PATH` instead of treating them as repo
  relative paths.
- Rehearsed `v0.5.0-beta.1` against a private external TypeScript product
  repository: easy init, doctor, native check detection, lint, typecheck,
  tests, and package-install readiness all passed when run with Python 3.12.
- Kept the documented public install target and package metadata aligned on
  `v0.5.0-beta.2` / `0.5.0b2`.

## v0.5.0-beta.1

This beta is the public package marker after alpha.79 clean-install rehearsal,
CodeMower.com dogfood/backfill verification, and dashboard data-coverage
clarity improvements.

### Changed

- Promoted the documented public install target from `v0.5.0-alpha.79` to
  `v0.5.0-beta.1`.
- Updated release-readiness output to report `release_tag` while retaining the
  legacy `alpha_tag` field for compatibility.
- Kept public docs, first-user rehearsal commands, package-index rehearsal
  commands, and package manifests aligned on `0.5.0b1`.
- Verified a non-editable local package-install rehearsal with a passing
  first-user readiness scorecard before the beta cut.

## v0.5.0-alpha.63

This alpha is the public package marker after sharing GitHub PR changed-file
fetching across provider runners.

### Changed

- Added `provider_runners.fetch_pull_request_files` as a shared paginated
  helper for GitHub pull-request file metadata.
- Local LLM audit now delegates PR metadata and changed-file fetching to shared
  provider-runner helpers while keeping raw file-content fetches and comment
  posting local to the lane.
- Added focused tests for shared file pagination, invalid GitHub file payloads,
  and local LLM compatibility wrapper behavior.
- Public install and release-readiness docs now point to `v0.5.0-alpha.63`.

## v0.5.0-alpha.62

This alpha is the public package marker after sharing GitHub PR diff fetching
across provider runners.

### Changed

- Added `provider_runners.fetch_pull_request_diff` so provider lanes can reuse
  the same GitHub PR diff request behavior.
- Gemini CLI now delegates PR metadata and diff fetching to shared
  provider-runner helpers while keeping its compatibility wrapper API.
- Hermes continues to call the Gemini compatibility wrappers, so existing
  Hermes calibration paths inherit the shared diff helper without a public
  interface change.
- Added focused tests for JSON PR metadata fetches and `diff` Accept-header
  behavior.
- Public install and release-readiness docs now point to `v0.5.0-alpha.62`.

## v0.5.0-alpha.61

This alpha is the public package marker after moving more provider-runner
plumbing out of CodeRabbit-specific code.

### Changed

- Added a shared `provider_runners.workspace` helper for local checkout status
  and head validation.
- CodeRabbit CLI now uses the shared workspace helper while keeping its
  provider-specific workspace error type.
- CodeRabbit CLI pull-request metadata reads now delegate to the shared
  provider-runner GitHub helper instead of carrying a duplicate REST client.
- Added focused tests for the new workspace helper and CodeRabbit GitHub
  metadata compatibility wrapper.
- Public install and release-readiness docs now point to `v0.5.0-alpha.61`.

## v0.5.0-alpha.60

This alpha is the public package marker after test-enforcing the doctor package
boundary.

### Changed

- Added doctor boundary tests that keep `doctor.py` as a thin CLI and
  compatibility adapter.
- The guard rejects direct imports of doctor check implementation modules such
  as runtime, GitHub, provider, Actions-cost, output, privacy, and cloud
  submodules.
- The guard covers package-relative, fully qualified, and legacy
  `tools.doctor_checks.*` import styles.
- Updated the code-structure roadmap to document the test-enforced doctor
  boundary.
- Public install and release-readiness docs now point to `v0.5.0-alpha.60`.

## v0.5.0-alpha.59

This alpha is the public package marker after adding a named doctor run-plan
registry.

### Changed

- Doctor now builds an explicit run plan from base stages plus optional GitHub
  and Code Mower Cloud stages.
- Doctor JSON/text output includes a token-safe `doctor.plan` setup check so
  first-time users and support logs show which diagnostic stages ran.
- `doctor.plan` is grouped with setup output instead of falling into a generic
  catch-all section.
- Added focused coverage for the doctor registry vocabulary, optional stage
  selection, and runner-level plan emission.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.59`.

## v0.5.0-alpha.58

This alpha is the public package marker after improving first-run doctor output
readability.

### Changed

- Human-readable `code-mower doctor` output now groups checks into setup,
  runtime, provider lane, GitHub, Code Mower Cloud, output, and other sections.
- Doctor output keeps existing check names, lane markers, messages, and
  remediation text intact while making first-run failures easier to scan.
- Sample doctor documentation now matches the grouped terminal output shape.
- Added focused coverage for doctor output grouping, empty-report rendering, and
  provider-lane grouping.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.58`.

## v0.5.0-alpha.57

This alpha is the public package marker after extracting CodeMower.com bundle
report payload helpers.

### Changed

- Cloud upload report payload construction now lives in
  `code_mower.cloud_client.reports`.
- Cloud upload orchestration keeps the existing public API while importing
  report payload helpers from the narrower cloud report boundary.
- Package manifests now include the cloud report payload helper module.
- Added focused coverage for metadata-only report summaries, embedded report
  text, invalid manifest report entries, non-UTF-8 report files, and report
  upload size guards.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.57`.

## v0.5.0-alpha.56

This alpha is the public package marker after extracting CodeMower.com bundle
manifest helpers.

### Changed

- Cloud bundle manifest loading and report target validation now live in
  `code_mower.cloud_client.manifest`.
- Cloud upload payload construction keeps the existing public API while
  importing manifest helpers from the narrower cloud manifest boundary.
- Package manifests now include the cloud manifest helper module.
- Added focused coverage for valid bundle manifests, unsupported schemas,
  unsafe report targets, and missing report files.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.57`.

## v0.5.0-alpha.55

This alpha is the public package marker after extracting CodeMower.com Git
metadata helpers.

### Changed

- Cloud Git remote metadata helpers now live in
  `code_mower.cloud_client.git_metadata`.
- Cloud event construction keeps building dogfood events while importing the
  Git helper from the narrower cloud metadata boundary.
- Package manifests now include the cloud Git metadata helper.
- Added focused unit coverage for GitHub remote slug parsing, non-repository
  fallback behavior, and best-effort Git command output.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.55`.

## v0.5.0-alpha.54

This alpha is the public package marker after extracting shared provider
process environment helpers.

### Changed

- Shared provider child-process environment construction now lives in
  `code_mower.provider_runners.process`.
- Gemini CLI, Hermes CLI, and CodeRabbit CLI wrappers use the shared helper for
  allowlisted ambient variables, isolated HOME/XDG paths, and provider-specific
  explicit environment values.
- Package manifests now include the shared provider process helper.
- Added focused unit coverage for ambient env filtering, isolated home handling,
  provider auth-key mapping, Hermes quiet flags, and CodeRabbit env allowlisting.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.54`.

## v0.5.0-alpha.53

This alpha is the public package marker after extracting shared provider git
helpers.

### Changed

- Shared provider-runner git helpers now live in
  `code_mower.provider_runners.git`.
- Gemini CLI and CodeRabbit CLI audit wrappers use the shared helper for local
  git command execution and HEAD lookup instead of keeping duplicate
  implementations.
- Package manifests now include the shared provider git helper.
- Added focused unit coverage for provider-runner git helper behavior.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.53`.

## v0.5.0-alpha.52

This alpha is the public package marker after extracting the doctor privacy
redaction helper.

### Changed

- Auth-probe output shape reporting now lives in
  `code_mower.doctor_checks.privacy`.
- Runtime and doctor compatibility exports still expose the redaction helper,
  while provider and GitHub doctor checks import it from the privacy boundary.
- Added focused `unittest` coverage that verifies auth probe details never
  preserve raw output content.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.52`.

## v0.5.0-alpha.51

This alpha is the public package marker after extracting shared doctor provider
auth smoke-probe helpers.

### Changed

- Provider auth smoke-probe JSON parsing and remediation now live in
  `code_mower.doctor_checks.provider_probe`.
- Local CLI doctor checks and provider registry exports share the same probe
  helper implementation.
- Added focused `unittest` coverage for noisy JSON extraction and auth-detail
  redaction.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.51`.

## v0.5.0-alpha.50

This alpha is the public package marker after extracting shared GitHub comment
formatting from the provider wrappers.

### Changed

- Shared audit comment truncation now lives in
  `code_mower.provider_runners.comments`.
- Codex and Claude audit wrappers both use the provider-runner comment limiter,
  preserving trailer state while avoiding duplicated GitHub comment-size logic.
- Added focused `unittest` coverage for comment truncation edge cases.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.50`.

## v0.5.0-alpha.49

This alpha is the public package marker after extracting shared repo-path
parsing from the provider wrappers.

### Changed

- Shared local repository path parsing now lives in
  `code_mower.provider_runners.repo_paths`.
- Codex and Claude audit wrappers both use the provider-runner parser, removing
  the remaining generic Claude dependency on Codex wrapper internals.
- Added focused `unittest` coverage for repo-path parsing so the package CI path
  does not depend on pytest.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.49`.

## v0.5.0-alpha.48

This alpha is the public package marker after the provider text/schema helper
extraction.

### Changed

- Shared provider text clipping, one-line sanitizing, and strict key-validation
  helpers now live in `code_mower.provider_runners.text_schema`.
- Codex and Claude audit wrappers both import those helpers from the
  provider-runner layer, removing another Claude dependency on Codex internals.
- Added focused unit coverage for the provider text/schema helper contract.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.48`.

## v0.5.0-alpha.47

This alpha is the public package marker after the first provider-runner seam
extractions.

### Changed

- Shared GitHub PR metadata and PR comment helpers now live in
  `code_mower.provider_runners.github_pr` instead of the Codex provider.
- Shared audit verdict artifact write/load/repost helpers now live in
  `code_mower.provider_runners.verdict_artifacts` instead of the Codex
  provider.
- Codex and Claude audit wrappers now import those provider-neutral helpers
  from `provider_runners`, reducing cross-provider coupling.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.47`.

## v0.5.0-alpha.46

This alpha is the next public package marker after the migration structure
hardening slices.

### Changed

- Package-install rehearsal internals now split install, venv, pip,
  command-runner, and toy-repo helpers into `code_mower.migration_install`.
- `code_mower.migration_rehearsal` now focuses on the fresh-repo rehearsal flow
  while preserving the previous compatibility import surface.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.46`.

## v0.5.0-alpha.45

This alpha continues the public-package structure hardening path after the
doctor and migration refactors.

### Changed

- GitHub doctor internals now split redacted `gh api` helpers from Actions
  billing/cost diagnostics, leaving repository setup orchestration in a smaller
  `github.py` module.
- Package-install rehearsals now keep first-user readiness artifacts and
  scorecards in `code_mower.migration_readiness`, while
  `code_mower.migration_rehearsal` stays focused on fresh-repo rehearsal
  execution.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.45`.

## v0.5.0-alpha.44

This alpha consolidates the recent structural cleanup into a cleaner public
package baseline for first-user rehearsals.

### Changed

- `code_mower.cloud` is now backed by `code_mower.cloud_client.operations` for
  dogfood upload, repo-sync, and reviewer-run orchestration.
- `code_mower.doctor` is now a smaller CLI adapter backed by split doctor
  modules for output rendering, first-run presets, package-aware template
  paths, and report orchestration.
- Package template/config path helpers moved into `code_mower.package_paths`,
  reducing package-materialization coupling while preserving the public command
  surface.
- Public install and release-readiness docs now point to
  `v0.5.0-alpha.44`.

## v0.5.0-alpha.21

This alpha makes package-index promotion setup more self-service.

### Changed

- `code-mower migration release-readiness` now reports setup URLs for the
  GitHub environments, release workflow, TestPyPI project, PyPI project, and
  trusted-publishing configuration pages.
- Release-readiness next actions now include relevant URLs in both JSON and text
  output.
- The PyPI release runbook documents those setup URLs directly.
- Public install docs now point to `v0.5.0-alpha.21`.

## v0.5.0-alpha.20

This alpha makes the full package-installed first-user rehearsal part of routine
public CI.

### Changed

- The main Code Mower CI job now runs
  `python -m code_mower.migration package-install-rehearsal` from the current
  checkout, proving the installed-package path in a fresh toy repository.
- `code-mower migration release-readiness --json` now fails if the CI
  package-install rehearsal gate is removed or weakened.
- Public release/readiness docs now treat the installed-package rehearsal as a
  routine PR gate, not only a manual pre-release habit.
- Public install docs now point to `v0.5.0-alpha.20`.

## v0.5.0-alpha.19

This alpha adds public maintainer hygiene for early adopters and makes release
readiness enforce the public support, security, and community-safety surface.

### Changed

- Added `SUPPORT.md` and `CODE_OF_CONDUCT.md`, with explicit guidance to avoid
  sharing tokens, private source, raw diffs, raw model transcripts, auth output,
  credentials, and customer data in public support channels.
- The README docs map now links support, security policy, and conduct docs.
- The source distribution now includes the support and conduct docs.
- `code-mower migration release-readiness --json` now verifies public
  maintainer docs are present, linked, and privacy-forward.
- Release hygiene tests now cover missing-doc, missing-link, and incomplete
  redaction-guidance failure paths.
- Public install docs now point to `v0.5.0-alpha.19`.

## v0.5.0-alpha.18

This alpha makes the package release-readiness check part of routine CI, so
future release candidates cannot drift from the package-index promotion gate.

### Changed

- The main Code Mower CI job now runs
  `python -m code_mower.migration release-readiness --json`.
- Release hygiene tests assert that the CI workflow keeps the release-readiness
  gate wired.
- Public install docs now point to `v0.5.0-alpha.18`.

## v0.5.0-alpha.17

This alpha adds a static release-readiness gate for package-index promotion,
so maintainers can verify the GitHub Release, TestPyPI, and PyPI plumbing
before cutting wider early-adopter releases.

### Changed

- `code-mower migration release-readiness --json` now checks package version
  consistency, release workflow gates, TestPyPI/PyPI publishing posture, and
  package-index rehearsal docs.
- The release-readiness gate verifies that the TestPyPI and PyPI jobs use the
  official `pypa/gh-action-pypi-publish` action, not just matching job names.
- Release hygiene tests now cover alpha, beta, release-candidate, and final
  tag derivation.
- Public install docs now point to `v0.5.0-alpha.17`.

## v0.5.0-alpha.16

This alpha adds the first package-index rehearsal lane for TestPyPI while
keeping production PyPI disabled by default.

### Changed

- The release workflow now has a dedicated `publish_testpypi` dispatch input
  and `publish-testpypi` job.
- TestPyPI publishing is gated by the separate `testpypi` GitHub environment
  and `CODE_MOWER_TESTPYPI_PUBLISH` repository variable.
- Production PyPI publishing remains gated by the separate `pypi` environment
  and `CODE_MOWER_PYPI_PUBLISH` variable.
- The PyPI release runbook now includes a workflow dispatch matrix for
  build-only, TestPyPI, and production PyPI release rehearsals.
- Public install docs now point to `v0.5.0-alpha.16`.

## v0.5.0-alpha.15

This alpha fixes the first-run package rehearsal command surfaces for current
GitHub-tag alpha installs.

### Changed

- `code-mower --help` now recommends the current GitHub alpha tag for
  `migration package-install-rehearsal`.
- `code-mower next-steps --profile recommended` derives the current GitHub
  alpha package spec from the installed package version.
- Alpha-facing docs and generated command catalogs no longer recommend the
  unavailable PyPI package placeholder before PyPI publishing is promoted.
- Public install docs now point to `v0.5.0-alpha.15`.

## v0.5.0-alpha.14

This alpha hardens the public release pipeline after the artifact-action
maintenance updates.

### Changed

- The GitHub Release workflow now downloads the built distribution artifact and
  runs `twine check dist/*` before optional PyPI publishing can start.
- The release workflow's artifact download path is exercised even when PyPI
  publishing is skipped.
- The PyPI release runbook documents the artifact verification job as a release
  gate.
- Public install docs now point to `v0.5.0-alpha.14`.

## v0.5.0-alpha.13

This alpha fixes the public repo's Dependabot Dependency Graph compatibility
after the pytest 9.1.0 maintenance update exposed that the standalone repo used
a nonstandard pip requirements filename.

### Changed

- The standalone repo now uses `requirements/requirements.txt` as its pip
  tooling requirements file, matching Dependabot's supported manifest naming.
- `code-mower bootstrap` defaults to `requirements/requirements.txt` instead
  of the extraction-era `tools/code_mower_requirements.txt` path.
- Package extraction metadata now renders the requirements file to
  `requirements/requirements.txt`.
- Public install docs now point to `v0.5.0-alpha.13`.

## v0.5.0-alpha.12

This alpha makes the first-user readiness scorecard more discoverable from the
default CLI and `next-steps` guidance.

### Changed

- Top-level `code-mower --help` now includes the package-install rehearsal in
  the common first-run path.
- `code-mower next-steps --profile recommended` now points to the
  `first_user_readiness` rehearsal result and lists the readiness scorecard
  artifact path.
- Public install docs now point to `v0.5.0-alpha.12`.

## v0.5.0-alpha.11

This alpha adds a first-user readiness scorecard to the package-install
rehearsal. The rehearsal already proved install, easy-mode setup, doctor, first
reports, and cloud dry-run behavior; the scorecard now turns that evidence into
an explicit release-gate summary.

### Added

- `migration package-install-rehearsal` now includes `first_user_readiness` in
  its JSON payload and writes `outputs/first-user-readiness.json`.
- The readiness scorecard verifies package install, easy-mode generated output,
  doctor completion, draft corpus/report generation, starter value report
  generation, cloud export, cloud upload dry-run privacy, and dogfood dry-run
  privacy.

### Changed

- Public install docs now point to `v0.5.0-alpha.11`.
- First-user rehearsal docs now list `first_user_readiness.status == pass` as a
  release-gate criterion.

## v0.5.0-alpha.10

This alpha fixes the first-user cloud dogfood preview path after alpha.9 exposed
that a production dry run still failed without a token. Dry runs now remain
network-safe and token-optional, while confirmed uploads still require an
explicit token.

### Changed

- `code-mower cloud dogfood --json` no longer fails when targeting
  `https://codemower.com/api/ingest` without `CODE_MOWER_CLOUD_TOKEN`, as long
  as `--yes` is not supplied.
- Cloud doctor can distinguish upload-readiness checks from dry-run previews, so
  missing tokens are warnings for previews and failures for confirmed uploads.
- Public install docs now point to `v0.5.0-alpha.10`.

### Fixed

- First-user dogfood dry runs now match the documented privacy posture: no token
  is required to inspect the metadata-only bundle, and no network upload occurs
  without `--yes`.

## v0.5.0-alpha.9

This alpha hardens the first-useful-report path. The package-install rehearsal
now proves that a fresh install can bootstrap a draft project corpus from PR
metadata and generate a draft reviewer value report before any paid or
networked lane is enabled.

### Added

- `code-mower next-steps` now recommends `calibration auto-discover` between
  first calibration runs and the first reviewer value report.
- Package-install rehearsal now writes an offline PR-list fixture, runs
  `calibration auto-discover`, and round-trips the generated draft corpus
  through `calibration value-report`.
- Alpha.9 first-user install rehearsal transcript covering the draft corpus and
  draft value-report artifacts.

### Changed

- Public install docs now point to `v0.5.0-alpha.9`.
- Public release docs now treat calibration auto-discovery as part of the
  release gate, while still requiring human disposition review before lane
  promotion.

## v0.5.0-alpha.8

This alpha hardens the first-user trust path: clearer package-index release
steps, tested cloud dogfood defaults, and a recorded fresh-install rehearsal.

### Added

- `cloud_client.dogfood` helpers for routine dogfood report discovery and
  dry-run preview shape.
- Public CLI contract tests for `code-mower cloud dogfood` dry-run default
  behavior and `code-mower cloud setup` token redaction.
- PyPI/TestPyPI release runbook for moving from GitHub-tag installs to package
  index installs once trusted publishing is configured.
- Alpha.8 first-user install rehearsal transcript.

### Changed

- Public install docs now point to `v0.5.0-alpha.8`.
- Cloud dogfood docs more clearly distinguish preview-by-default from
  confirmed upload with `--yes`.
- Packaging metadata now uses the modern SPDX license string form, removing a
  setuptools release-build deprecation warning.

## v0.5.0-alpha.7

This alpha tightens the early-adopter handoff from local reports into the
optional CodeMower.com dogfood loop.

### Added

- `code-mower next-steps` now includes the routine `cloud dogfood` dry-run and
  confirmed-upload commands after the lower-level bundle upload preview.
- Easy-mode smoke rehearsal coverage for `code-mower cloud dogfood`,
  so release checks exercise the dashboard-oriented metadata path.

### Changed

- Public install docs now point to `v0.5.0-alpha.7`.
- Cloud sharing docs more clearly separate one-off bundle upload from routine
  dogfood metadata uploads.

## v0.5.0-alpha.5

This alpha sharpens the first-user preflight path based on fresh-eyes feedback
from the public repo and CodeMower.com onboarding flow.

### Added

- `code-mower doctor --preflight` as a friendlier alias for the v0.5
  early-adopter doctor preset.
- Release-hygiene tests proving preflight defaults and tokenless cloud
  upload dry-run behavior.

### Changed

- First-user docs now lead with `doctor --preflight` while keeping
  `doctor --v05` as the versioned scripting alias.

## v0.5.0-alpha.4

This alpha adds the public release plumbing needed before inviting a wider
friendly-user cohort.

### Added

- GitHub release workflow that builds source/wheel distributions and can publish
  to PyPI after trusted publishing is configured.
- Reviewer-metrics core tests covering spend, latency, event-log aggregation,
  and unsupported calibration report modes.
- Alpha.4 first-run rehearsal transcript for the public org repository.

### Changed

- Version and public install docs now point to `v0.5.0-alpha.4`.
- Public release checklist now treats PyPI packaging as present but gated until
  repository publishing credentials are configured.

### Known Limitations

- GitHub tag install remains the primary early-adopter install path until PyPI
  trusted publishing is enabled for `codemower-ai/code-mower`.

## v0.5.0-alpha.3

This is the first public alpha intended to be shared from the
`codemower-ai/code-mower` organization.

### Added

- Public-first README copy with concrete `doctor --v05` output.
- A sample doctor transcript in `docs/sample-doctor-output.md`.
- A 10-minute first-run path that starts with GitHub install, `init --easy`,
  `doctor --v05`, and a starter value report.
- Optional CodeMower.com cloud-sharing docs with metadata-only privacy
  boundaries.
- Conservative Ruff linting in CI (`E`/`F`, with line length formatting left
  alone for now).
- Fresh-clone and easy-mode smoke rehearsals for release validation.

### Changed

- Public documentation now points at
  `https://github.com/codemower-ai/code-mower` instead of the earlier personal
  repository.
- Cloud sharing is framed as optional: local audits, local value reports, and
  dry-run upload checks do not require a CodeMower.com account.
- Provider guidance is conservative by default. Codex and Claude are the first
  structured local audit lanes; other providers start informational or manual
  until calibration evidence supports promotion.

### Known Limitations

- PyPI publishing is not live yet. Install from the tagged GitHub repository.
- Code Mower is GitHub-first; GitLab, Bitbucket, and ACP bridges are roadmap
  items.
- Some provider integrations are calibration/manual lanes, not production merge
  gates.
- The hosted benchmark dashboard is early and metadata-first. Cohort
  benchmarking becomes more valuable as more teams opt in.
- Large extraction-era modules remain readable but should be decomposed before
  v1.0 where that improves contributor onboarding.
