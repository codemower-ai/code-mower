# Code Mower Current State And Roadmap

This page is the short source of truth for the public OSS package and its
near-term product direction. Release-specific history belongs in the
[changelog](../CHANGELOG.md) and [release-history index](release-history.md).

## Product Position

Code Mower is a supervised operating layer for teams using multiple AI coding
agents under the **"Bring Your Own Orchestrator, Builders and Reviewers"**
principle: the user owns the engineering work, orchestrators, builders,
reviewers, and execution environments are interchangeable, while policy,
provenance, independent verification, and delivery history persist across them
(see [BYO-Orchestrator Architecture & Roadmap](byo-orchestrator-architecture.md)):

- any MCP-capable host can orchestrate, and handoffs never swap authority or active builders;
- one builder owns each branch;
- independent reviewers evaluate the current pull-request head;
- repository policy decides which reviews can affect merge readiness; and
- optional context providers supply evidence without gaining build, review,
  tracker-write, or merge authority.

The product is useful without CodeMower.com. Cloud sharing is optional and
dry-run-first.

## Current Source And Published Baseline

This source defines Code Mower `v4.2.1`, with package spec
`code-mower==4.2.1`. Confirm the release tag on GitHub Releases and the package
version on the selected index before using an index install command; source
version and publication state are separate facts.

<!-- code-mower:historical:start -->
The previous published baseline is
[v4.0.0](https://github.com/codemower-ai/code-mower/releases/tag/v4.0.0)
(`f9eec70d8ba790604cb1ab414cac65604a357482`,
[PR #1657](https://github.com/codemower-ai/code-mower/pull/1657); see
[release notes](v400-release-notes.md),
[qualification contract](v400-qualification.md), and
[publication runbook](v400-release-runbook.md)), building on
[v3.7.0](https://github.com/codemower-ai/code-mower/releases/tag/v3.7.0)
(`c457296d0b65216aaea2a757c5a749a8fecf682a`,
[PR #1629](https://github.com/codemower-ai/code-mower/pull/1629); see
[release notes](v370-release-notes.md),
[qualification contract](v370-qualification.md), and
[publication runbook](v370-release-runbook.md)), building on
[v3.6.0](https://github.com/codemower-ai/code-mower/releases/tag/v3.6.0)
(`728bcbad597a68c79a44c3f514ebdd8436c569f5`,
[PR #1620](https://github.com/codemower-ai/code-mower/pull/1620); see
[release notes](v360-release-notes.md),
[qualification contract](v360-qualification.md), and
[publication runbook](v360-release-runbook.md)), building on
[v3.5.0](https://github.com/codemower-ai/code-mower/releases/tag/v3.5.0)
(`9644acd3d2de300a230366a32f0508215aec791c`,
[PR #1608](https://github.com/codemower-ai/code-mower/pull/1608), closed
[Epic #1596](https://github.com/codemower-ai/code-mower/issues/1596); see
[release notes](v350-release-notes.md),
[qualification contract](v350-qualification.md), and
[publication runbook](v350-release-runbook.md)), building on
[v3.4.0](https://github.com/codemower-ai/code-mower/releases/tag/v3.4.0)
(`72a204586928034833b84b849d7c06b637caf1c1`,
[PR #1592](https://github.com/codemower-ai/code-mower/pull/1592), closed
[Epic #1574](https://github.com/codemower-ai/code-mower/issues/1574); see
[release notes](v340-release-notes.md),
[qualification contract](v340-qualification.md), and
[publication runbook](v340-release-runbook.md)), building on
[v3.3.1](https://github.com/codemower-ai/code-mower/releases/tag/v3.3.1)
(`d017cb0db077e86f956fa56c5abc460aaddd84c9`,
[PR #1571](https://github.com/codemower-ai/code-mower/pull/1571), closed
[Issue #1569](https://github.com/codemower-ai/code-mower/issues/1569); see
[release notes](v331-release-notes.md),
[qualification contract](v331-qualification.md), and
[publication runbook](v331-release-runbook.md)), building on
[v3.3.0](https://github.com/codemower-ai/code-mower/releases/tag/v3.3.0)
(`17ec70cf7b33e886bf41657ccf50ea279beba54e`,
[PR #1562](https://github.com/codemower-ai/code-mower/pull/1562), closed
[Epic #1545](https://github.com/codemower-ai/code-mower/issues/1545); see
[release notes](v330-release-notes.md),
[qualification contract](v330-qualification.md), and
[publication runbook](v330-release-runbook.md)), building on
[v3.2.0](https://github.com/codemower-ai/code-mower/releases/tag/v3.2.0)
(`f77f6d238403bdc4280876374a78d6acee8c8a84`,
[PR #1542](https://github.com/codemower-ai/code-mower/pull/1542), closed
[Epic #1485](https://github.com/codemower-ai/code-mower/issues/1485); see
[release notes](v320-release-notes.md),
[qualification contract](v320-qualification.md), and
[publication runbook](v320-release-runbook.md)), building on
[v3.1.0](https://github.com/codemower-ai/code-mower/releases/tag/v3.1.0)
(`f0f840763c1f4de05d3de102f63a0ca649dfc899`,
[PR #1483](https://github.com/codemower-ai/code-mower/pull/1483), closed
[Epic #1467](https://github.com/codemower-ai/code-mower/issues/1467); see
[release notes](v310-release-notes.md),
[qualification contract](v310-qualification.md), and
[publication runbook](v310-release-runbook.md)), building on
[v3.0.0](https://github.com/codemower-ai/code-mower/releases/tag/v3.0.0)
(`5595e4834bc645610baf453c5bd006cb0f15c9c5`,
[PR #1464](https://github.com/codemower-ai/code-mower/pull/1464), closed
[Epic #1441](https://github.com/codemower-ai/code-mower/issues/1441); see
[release notes](v300-release-notes.md),
[qualification contract](v300-qualification.md), and
[publication runbook](v300-release-runbook.md)), building on
[v2.3.0](https://github.com/codemower-ai/code-mower/releases/tag/v2.3.0)
(`aea8b50ba927c4b745de4bbc84c778c7231fae54`,
[PR #1438](https://github.com/codemower-ai/code-mower/pull/1438), published on
canonical PyPI and GitHub Releases; see [release notes](v230-release-notes.md),
[qualification contract](v230-qualification.md), and
[publication runbook](v230-release-runbook.md)), building on
[v2.2.0](https://github.com/codemower-ai/code-mower/releases/tag/v2.2.0)
(`4820e59f`, [PR #1418](https://github.com/codemower-ai/code-mower/pull/1418),
closed [Epic #1386](https://github.com/codemower-ai/code-mower/issues/1386)),
[v2.1.0](https://github.com/codemower-ai/code-mower/releases/tag/v2.1.0)
(`e7a92096`, [PR #1402](https://github.com/codemower-ai/code-mower/pull/1402),
closed [Epic #1384](https://github.com/codemower-ai/code-mower/issues/1384)),
and [v2.0.0](https://github.com/codemower-ai/code-mower/releases/tag/v2.0.0)
(`aaafa183`, [PR #1380](https://github.com/codemower-ai/code-mower/pull/1380),
[PR #1382](https://github.com/codemower-ai/code-mower/pull/1382), closed
[Epic #1160](https://github.com/codemower-ai/code-mower/issues/1160)).
<!-- code-mower:historical:end -->

Live published deployment posture (**Code Mower `v4.2.0`** — `96b6aff2`,
[PR #1709](https://github.com/codemower-ai/code-mower/pull/1709), building on
`v4.1.1` — live across PyPI, GitHub Releases, Railway Cloud Gate with
`owner/*` wildcards, the Mac Studio worker host, local CLI, **CodeMower.com**
(`05c2468`) on Vercel and Supabase, and `9/9` fleet repos with
`code-mower doctor --fleet` `0` failures; see
[v4.2.0 release notes](v420-release-notes.md)):

- **Railway Hosted Cloud Gate (`v4.2.0`):** multi-installation `active_pr_ops`
  on the 6-layer acyclic `src/code_mower/github_app/` pipeline, `.code-mower/policy.yml`-only
  SQLite caching, Check Run-only attestation, `owner/*` wildcard allowlists
  with `/readyz` isolation for quarantined single-PR `ContractError` failures,
  pure-deletion `pr_size` exemption, HMAC-signed `/api/internal/gate/sync-installation`
  sync, optional `ci_required: false`, authenticated S2S `POST /internal/decisions`
  for 1-click web owner approvals/waivers, `builder:external-bot` provenance,
  repeatable `--waive` + `--resolves test_integrity`, opt-in stewarding +
  non-protected squash `auto_merge`, live PR context + signed
  `worker_heartbeat` / `lane_health` telemetry across `9/9` active enforced
  repositories, and the landed OSS dual-vendor `managed_reviewer/` scaffold
  (`#1694`, `#1700`, `#1702`) for Phase C2 hosted audits;
- **Mac Studio worker (`v4.2.0`):** single supervised `code-mower worker`
  daemon under macOS `launchd` `gui/<uid>` (`codex`, `claude`, `antigravity`),
  deterministic per-host+install `worker_id`, hardened large-repo bare mirror
  cloning (`600s` timeout, atomic staging, corrupt-mirror cleanup), local CLI
  `lane_health` probing, `docs/SECURITY.md` injection, effort-tier routing,
  oversized Claude diff deletion summaries, P0–P2 severity-priority sorting +
  valid `CODE_MOWER_DECISION` P3 suppression, and adaptive large-diff Codex
  audits; and
- **CLI, MCP & fleet (`v4.2.0`):** `13` core commands (including zero-config
  `code-mower council`), 8-tool Observe-only `code-mower mcp serve`
  (`schema_version: "1.0"`) with multi-clone `fleet.json` registry (`#1691`,
  `#1693`, `#1696`, `#1701`, `#1704`, `#1706`), local `preflight.py`
  pure-deletion diff summarization parity (`#1690`), harness-aware Decision
  Card UX in global `agent sync-rules` / `AGENT_RULES.md` (`#1692`), locked
  BYO-Orchestrator, MCP Server, and Agent Coordination ADRs (`#1685`, `#1686`,
  `#1689`, `#1707`; coordination decisions locked on `main` in `#1710`), and `9/9` zero-workflow `.code-mower/policy.yml`
  fleet repos (`0` failed checks in `code-mower doctor --fleet`).

Next milestone priorities tracked on `main` (see
[Near-Term Roadmap](#near-term-roadmap),
[BYO-Orchestrator Architecture & Roadmap](byo-orchestrator-architecture.md), and
[ADR: Vendor-Independent Agent Coordination Protocol](adr-agent-coordination.md)):
prioritize an urgent **`v4.2.1`** hardening sweep (all 22 findings across
`#1695`, `#1697`, `#1698`, `#1699`, `#1703`, `#1705`, `#1708` + trust-invariant
P2 graduation guard) before live Chief-of-Staff use; run the compressed `v4.2.0`
Observe MCP multi-clone pilot in parallel with legacy decoupling analysis
(`context_prepare.py`, `cloud_client/operations.py`) before retiring ~16.6k LOC
of frozen legacy modules (`work_orders.py`, `board*.py`, `supervisor*.py`,
`operator_store*.py`; the `v4.2.1` Observe MCP pilot passed, so the legacy local
Board CLI is now being retired in favor of `code-mower mcp serve` and
<https://codemower.com/app>); deliver
**Agent Coordination Phase 1** (`v4.2.x`: `fleet.json` `agents` map, read-only
trusted-author marker parser with `identity_assurance: "advisory_tier_0"`, and
`mower_agent_inbox` / `mower_request_status` under `schema_version: "1.1"`);
ship **`v4.3.0`** opt-in Advise MCP (`--enable-advisory`), create-only remote
reservations (**Locked (Owner-Confirmed 2026-12-31):** vendor-independent
`cm-claim/<task-id>` claim ref + `<vendor>/<task-id>` implementation branch),
preview-first `--apply` coordination helpers, and Tier 1 scoped builder
credentials; and advance hosted zero-infra audits & managed trial
(Phase C2 M2–M4 on `managed_reviewer/`) into hosted Streamable HTTP `/api/mcp`
(**`v4.4.0`** / `codemower.com v2.3.0`).

Historical v1.4.x artifacts and qualification records remain unchanged.

`v1.4.0`, `v1.4.1` and `v1.4.2` have all shipped, and the v1.4.0 and v1.4.1
artifacts remain unchanged. The published baselines require Python 3.12 or
newer. Each provides:

- pipx, uv tool, and contributor installation paths;
- safe setup previews and selectable participants;
- a Claude + Codex default reviewer and builder profile;
- host-led session briefs with a local single-orchestrator lease;
- local and hosted builder provenance, delivery, and recovery contracts;
- current-head Codex and Claude audit lanes;
- a GitHub-first reviewer gate and optional guarded Jira Cloud tracker;
- local lane status, Board, productivity, calibration, and provider scorecards;
- release qualification and resumable provider campaigns; and
- optional Coworker organizational context through a protected local store.

The v1.4.0 guided context workflow derives repository, work item, selected
connection, policy, packet, builder, pull-request head, input revision, reviewer,
and feedback recipient from the session. Fetch, delivery, attachment, review,
and feedback retain explicit authorization, expiry, and refresh checks.

## Capability Matrix

| Capability | Current behavior |
| --- | --- |
| Policy | `.code-mower/policy.yml` exposes 6 core control knobs (`preset`, `blocking`, `lanes`, `gate_publisher`, `protected_paths`, `budgets`) plus optional `effort`, `steward`, `publication`, `auto_approve`, `auto_merge`, and `ci_required` (`ci_required: false` for pure docs/notes repos) |
| Threat-model & effort routing | Auto-injects default-branch `docs/SECURITY.md` (`<= 8 KB`) into peer audit prompts (`code-mower init` scaffolds tier templates) and routes `low` / `medium` / `high` reasoning effort by touched path scope |
| Zero-workflow Hosted Cloud App | Publishes `code-mower/gate` without copied workflows, supports `owner/*` wildcard allowlists with per-PR `ContractError` isolation, and accepts authenticated S2S `POST /internal/decisions`. Optional `active_pr_ops` adds audit dispatch, owner notifications, opt-in PR stewarding, and fix coordination. |
| Day-2 fleet upgrades | `code-mower upgrade --fleet` verifies Cloud Gate `/readyz`, checks `PATH` CLI shadowing (`shutil.which("code-mower")`), updates the local CLI, globally drains the worker pool (`worker_id: "*"`) via `POST /worker/drain` before upgrading/resuming remote SSH workers (with CAS resume checks), and runs installed-CLI `doctor --fleet` |
| Seeded-defect verification | `code-mower smoke` verifies `red -> fixed -> green` offline by default |
| Calibration-earned `auto_approve` | Off by default and advisory only. Protected paths always require human approval. |
| PR-size guardrails | `preflight` warns above 75% of the line budget and blocks oversized PRs by default. `code-mower agent install-hooks` adds a local pre-push check. The hosted gate checks configured `max_pr_lines` and `max_pr_files` before audit dispatch. |
| CLI | `code-mower --help` lists 13 core commands (`init`, `doctor`, `policy`, `preflight`, `council`, `app`, `worker`, `upgrade`, `gate`, `replay`, `board`, `mcp`, `smoke`). Use `--help-all` for `decide` (`--waive`, `--resolves protected_path\|pr_size\|test_integrity`), optional integrations, and legacy commands. |
| Default participants | Claude Code and Codex |
| Participant selection | `lanes` in `.code-mower/policy.yml` and `--with` on `code-mower session start` |
| Session orchestration | Host-led operating brief and local lease; the command does not launch every provider |
| Qualified session hosts | Codex, Claude Code, Grok Build (formerly Cursor), and Antigravity (owner-directed) |
| Other recognized participants | Grok Bot and Muse retain existing host policy; Devin orchestration is ineligible under default source role admission unless explicitly owner-overridden on a capable transport |
| First-class local builders | Codex and Claude; maintained Devin builder lane is opt-in |
| Hosted builders | Explicit provider-specific dispatch and provenance; no implicit trust or merge authority |
| Merge-eligible reviewers | Codex and Claude by default; calibrated opt-in Antigravity (`antigravity_cli`) 3rd peer lane (`antigravity-reviewer-v210`) |
| Informational reviewers | Devin CLI and other optional providers until their evidence supports promotion |
| Organizational context | Optional Coworker packets for approved Claude/Codex/Devin/Antigravity roles, subject to role admission |
| Repository context graph | Provider-neutral packet extension, offline scope/freshness checks, and a revision-bound local graph lifecycle; Graphify is an optional bounded provider with no default dependency |
| Work tracking | GitHub Issues by default; Jira Cloud optional, bounded, and dry-run-first for writes |
| Team interaction | CLI, GitHub, local Board, optional CodeMower.com metadata views, and optional private-workspace Slack through the bounded hosted bridge and qualified Codex supervisor |

Provider selection, execution transport, and review authority are separate.
For example, selecting Devin does not promote the Devin reviewer, and selecting
Coworker does not make it a participant. The detailed source of truth is the
[Provider Matrix](provider-matrix.md).

## Installation And First Use

Follow [Install And Bootstrap](install.md), then choose a setup path.

**Pure Cloud Gate (`v4.2.0`).** Follow the [zero-workflow guide](v2-zero-workflow-onboarding.md)
to install the Hosted GitHub App and connect independent reviewers.

1. Preview `code-mower init --preset team` (or `--preset solo` / `--preset regulated`).
   After review, rerun with `--apply`, validate `.code-mower/policy.yml` with
   `code-mower policy validate`, and commit the policy.
2. Provision or connect the Cloud Gate App following [GitHub App Setup](github-app-setup.md)
   (for self-hosted bootstrap, preview `code-mower app create --webhook-url https://<your-gate-host>/webhook --profile active_pr_ops --allow-checks-write --allow-actions-read --allow-contents-read`
   and pair a worker host with `code-mower worker pair --control-plane-url https://<your-gate-host> --lanes codex,claude --token-stdin --apply`),
   then run `code-mower smoke` for a local rehearsal.
3. Verify `code-mower/gate` on a live PR before binding it as a required check
   to the Cloud Gate GitHub App. See [Try Code Mower In 10 Minutes](try-in-10-minutes.md)
   for the first audited PR.

Existing repositories should inspect setup drift before copying new generated
files; see [Upgrade An Existing Repository](upgrade-existing-repo.md).

Published-release evidence belongs on the corresponding GitHub release and
release PR. Maintainers can reproduce the package path with the
[First-User Install Rehearsal](first-user-install-rehearsal.md).

## Local And Cloud Boundaries

Local runners hold source code, diffs, worktrees, provider credentials, raw
provider output, and private context. The Hosted Cloud Gate coordinates
exact-HEAD Check Runs, labels, rolling PR comments, and `code-mower/gate`
statuses from `.code-mower/policy.yml` without copied control-plane workflows.

Default cloud bundles exclude:

- source code and raw diffs;
- model prompts and transcripts;
- raw stdout/stderr and auth output;
- issue body text;
- credentials and secret values;
- private Coworker evidence and account bindings;
- Slack command and modal prose, raw authenticated requests and routing
  identities; and
- private Slack member, repository and channel mappings.

CodeMower.com currently exposes a health endpoint, sign-in, private dashboards,
metadata ingestion, evidence/detail views, productivity summaries, provider
scorecards, and self-service metadata export/deletion. Dashboard routes require
sign-in. Cross-team cohort benchmarks and automated retention jobs remain
future hosted-service work.

## Known Limits

- Code Mower remains GitHub-first for pull requests, checks, and merge gates.
- `session start` prepares state and instructions; it is not a universal
  multi-provider process launcher.
- Devin has stronger builder support than reviewer or orchestrator support.
- Private Coworker delivery is limited to explicitly approved Claude, Codex,
  Devin, and Antigravity roles.
- Graphify's bounded provider foundation shipped in v1.4.0; its complete
  qualified integration, scorecard and query behavior shipped in v1.4.1. It
  remains optional and has no default dependency.
- Slack in v4.2.0 retains one private workspace with explicit member, repository
  and private-channel mappings plus private start, status, answer and
  confirmed-cancel interactions. Metadata-only lifecycle summaries remain
  disabled until the hosted service advertises the exact accepted contract.
  Slack-to-Board links, Slack Connect, public channels and richer Slack UX are
  deferred.
- Provider cost fields remain unknown when the provider does not return them.
- A successful release campaign proves installation and operational transport,
  not builder quality or reviewer promotion readiness.
- Auto-discovered calibration cases are proposals that require human
  adjudication.
- Broad unattended rollout and uncalibrated merge gates are outside the current
  product posture.

<!-- code-mower:historical:start -->
## What Changed In v4.1.0

`v4.1.0` (`0d260a4f`, [PR #1676](https://github.com/codemower-ai/code-mower/pull/1676))
completes the `~38.3k` net LOC zero-legacy OSS purge (consolidating shared fleet
exec/SSH/plist/probe helpers into `fleet_exec.py` and removing legacy `tools/`
mirrors, `templates/lanes/`, `runners.py`, legacy Actions/runner/v1-adoption
doctor checks, `migration.py`, `package*.py`, and `code-mower-package-manifest.json`
in `#1666`, `#1669`–`#1671`, `#1673`–`#1675`), adds `owner/*` wildcard
allowlists with per-PR `ContractError` isolation (`#1663`), hardens large-repo
bare mirror cloning and pins the `/api/ingest` 12-key receipt contract
(`#1662`), ships optional `ci_required: false` plus `code-mower init --with-starter-ci`
/ `--no-ci-required` (`#1667`), adds authenticated S2S `POST /internal/decisions`
for 1-click web owner approvals/waivers (`#1668`), verifies `PATH` CLI shadowing
in `upgrade --fleet` and cleans up v4 rules wording (`#1661`), and relies on
`preset: solo`'s `p2_round_limit=2` default while retiring
`calibration-bench.yml` and `antigravity-shadow-audit.yml` (`#1660`, `#1664`).
See [v4.1.0 release notes](v410-release-notes.md) and
[v4.1.0 qualification](v410-qualification.md).

## What Changed In v4.0.0

`v4.0.0` completes the zero-legacy Cloud Gate v4.0 architecture and 6-layer acyclic reconciler pipeline (`#1636`–`#1656`, removing `~6,950` net LOC of legacy code across Waves V4-A/B/C and decomposing `doctor_fleet.py` `1,843 → 549 LOC` and `github_app/reconciler.py` `4,933 → 1,692 LOC`), adds zero-config multi-model `code-mower council` (`#1635`), lowers `preset: solo` P2 defaults to `2` with `--resolves test_integrity` and permanent Rule 9/10 sync (`#1633`, `#1654`), adds `builder:external-bot` provenance for verified Dependabot/Renovate PRs (`#1632`), streams metadata-only PR context plus signed `worker_heartbeat` and `lane_health` telemetry (`#1638`, `#1646`), and hardens PyPI Simple-index retries, preflight worktree cleanup, ephemeral-CI catalog dedup, and adaptive large-diff Codex audits (`#1634`, `#1653`). See [v4.0.0 release notes](v400-release-notes.md) and [v4.0.0 qualification](v400-qualification.md).

## What Changed In v3.7.0

`v3.7.0` resolves all three `v3.6.0` graduated P2 follow-ups (`#1614` in
`#1624`, `#1617` in `#1625`, `#1616` in `#1628`), adds repeatable `--waive`
support in a single `code-mower decide` comment (`decisions.py`,
`tools/decisions.py`, `#1622`), clarifies `doctor --fleet` hybrid `cloud_app`
`version_pin` diagnostics and extracts `fleet_gh_api.py` (`#1623`), extracts
steward CI summary and auto-merge helpers from `github_app/reconciler.py` into
`github_app/steward.py` (`#1627`), and syncs live `v3.6.0` deployment posture
and `v3.7.0` priorities (`#1621`). See
[v3.7.0 release notes](v370-release-notes.md) and
[v3.7.0 qualification](v370-qualification.md).

## What Changed In v3.6.0

`v3.6.0` adds opt-in fail-open Cloud Gate internal evaluation and PR lifecycle
events (`github_app/gate_events.py` → `codemower.com` `/api/internal/gate/events`,
`#1613`), `code-mower decide --post --wait` governance UX (`decide_wait.py`,
`#1619`), UUIDv5 + 24h local TTL deduplication for `provider_catalog_snapshot`
telemetry (`#1611`), bounded retries for `self_update.py` PyPI lookups and
`doctor_fleet.py` `gh api` calls (`#1610`), resolution of all three `v3.5.0`
graduated P2 follow-ups (`#1604`, `#1605`, `#1606` in `#1612`), extractions of
fleet upgrade orchestration to `fleet_thin_upgrade.py` (`#1615`) and P2
follow-up helpers from `github_app/reconciler.py` to
`github_app/gate_decisions.py` (`#1618`), and live `v3.5.0` posture and roadmap
doc sync (`#1609`), while tracking three auto-filed P2 follow-ups (`#1614`,
`#1616`, `#1617`). See [v3.6.0 release notes](v360-release-notes.md) and
[v3.6.0 qualification](v360-qualification.md).

## What Changed In v3.5.0

`v3.5.0` (`9644acd3`, [PR #1608](https://github.com/codemower-ai/code-mower/pull/1608),
closed [Epic #1596](https://github.com/codemower-ai/code-mower/issues/1596))
adds opt-in fail-open Cloud Gate `reviewer_run` telemetry with worker verdict
metadata forwarding (`github_app/cloud_telemetry.py`, `#1603`), turnkey
`code-mower decide --pr <N> --resolves <protected_path|pr_size>` governance and
broader `scripts/render_release.py` doc coverage (`#1598`), hardened
`self_update --refresh` (`UV_NO_CACHE=1`/retry), persistent `worker-state.json`
identity, and short-hostname collision fixes (closes `#1585`, `#1607`),
`fleet_heartbeat.py` worker-mode recovery fixes (closes `#1581`, `#1601`),
debouncer backpressure retry, pending-key cap, and queue ack hardening (closes
`#1586`, `#1599`), Shared-Workstation Rule 8 and read-only preflight stale-base
warnings (`#1597`), isolated Devin post-review verification (`#1594`),
extractions of `github_app/gate_decisions.py` (`#1600`) and
`fleet_thin_upgrade.py` (`#1602`), and point-release CodeMower.com parity
requirements (`#1593`, `#1595`). See [v3.5.0 release notes](v350-release-notes.md)
and [v3.5.0 qualification](v350-qualification.md).

## What Changed In v3.4.0

`v3.4.0` (`72a20458`, [PR #1592](https://github.com/codemower-ai/code-mower/pull/1592),
closed [Epic #1574](https://github.com/codemower-ai/code-mower/issues/1574))
delivers ~3x faster 3-way sharded PR CI (`#1577`, `#1583`, `#1588`), 45x faster
cold CLI module import (`740ms` → `16ms`, `#1582`), monolith test splits for
`test_github_app.py` (`#1589`) and `test_release_hygiene.py` (`#1590`),
stateless self-echo webhook filtering (`#1572`) plus bounded trailing-edge
commit-SHA webhook debouncing (`#1579`), hostname-normalized fleet upgrades and
`--skip-cloud-gate` `/livez` resilience (`#1578`), `--worker-host` parity in
`fleet_heartbeat.py` and compact `doctor --fleet` summary tables (`#1575`),
isolated Devin CLI workspace auditing (`#1580`), extraction of
`fleet_health_checks.py` (`#1584`) and `github_app/models.py` (`#1587`), and
extended `render_release.py` coverage plus P2 follow-ups `#1557`/`#1568`
(`#1576`), and `self_update` monotonic clock forwarding + test import fixes
(`#1591`). See [v3.4.0 release notes](v340-release-notes.md) and
[v3.4.0 qualification](v340-qualification.md).

## What Changed In v3.3.0

`v3.3.0` ([Epic #1545](https://github.com/codemower-ai/code-mower/issues/1545))
delivers preset-aware `p2_round_limit` defaults and 3-round single-lane P2
convergence (`#1549`), 900s Antigravity preflight timeouts (`#1548`), unified
`--worker-host` / `fleet.json:worker_host` across `fleet init-config` and
`doctor --fleet` (`#1560`), bounded PEP 691 PyPI propagation retry and
`--refresh` in `code-mower self-update` (`#1551`), targeted per-branch
closed-PR lookup (`#1554`), automated active-doc version-pin syncing in
`scripts/render_release.py` (`#1547`), hardened probe trust (`#1544`, `#1556`),
incremental decomposition of `reconciler.py` (`#1553`) and `doctor_fleet.py`
(`#1561`), and all 6 `v3.2.0` graduated P2 follow-ups (`#1546`, `#1550`,
`#1555`). See [v3.3.0 release notes](v330-release-notes.md) and
[v3.3.0 qualification](v330-qualification.md).

## What Changed In v3.2.0

`v3.2.0` (`f77f6d23`, [PR #1542](https://github.com/codemower-ai/code-mower/pull/1542),
closed [Epic #1485](https://github.com/codemower-ai/code-mower/issues/1485))
delivers threat-model-aware audits (`docs/SECURITY.md` default-branch injection
and `init` tier templates), opt-in Cloud Gate PR stewarding (rolling CI-failure
comments, behind-base branch auto-updates, and versioned SQLite policy caching),
effort-tiered audit routing (`low`/`medium`/`high`), one-command Day-2 fleet
upgrades (`code-mower upgrade --fleet`, closing #1458), and graduated v3.1.0 P2
follow-ups (#1473, #1474, #1477, #1478). See
[v3.2.0 release notes](v320-release-notes.md) and
[v3.2.0 qualification](v320-qualification.md).

## What Changed In v3.1.0

`v3.1.0` (`f0f84076`, [PR #1483](https://github.com/codemower-ai/code-mower/pull/1483))
sharpens Day-2 operations, CLI ergonomics, and builder visibility on top of
Pure Cloud Gate:

- **Rolling PR comment mirror for blocked findings (`#1476`):** When
  `publication.include_structured_findings: true` (default in
  `code-mower init --preset solo|team` and opt-in under `regulated`), Cloud
  Gate best-effort mirrors sanitized blocked findings into one rolling PR
  comment per lane (and marks it resolved on `PASS`) so hosted/CLI builders
  without `checks: read` never hit a blind spot.
- **Durable worker drain/resume (`#1468`):** Adds `POST /worker/drain`,
  `POST /worker/resume`, atomic lease-claim drain enforcement, and live
  drain/in-flight telemetry on `GET /worker/status`.
- **Opt-in docs-only severity override (`#1469`):** `blocking.docs_only_severities`
  enforced fail-closed via `git diff --raw -z` across `worker`, `codex`,
  `claude`, `antigravity`, and `preflight`.
- **Core CLI & native policy alignment (`#1470`, `#1471`, `#1475`):** Promotes
  `app` and `worker` into top-level `code-mower --help` (demoting legacy
  `runners` to `--help-all`), aligns `doctor` and `controller` natively with
  `.code-mower/policy.yml`, resolves graduated P2 follow-ups (`#1446`, `#1461`),
  and adds automated CI/doc contract verification (`tests/test_ci_and_doc_contracts.py`).
- **Security & hygiene hardening (`#1479`, `#1480`, `#1481`):** Refuses
  symlinks in context packs, validates size-guardrail override labels, and
  percent-encodes `local_llm` contents API paths.

See [v3.1.0 release notes](v310-release-notes.md) and
[v3.1.0 qualification](v310-qualification.md).

## What Changed In v3.0.0

`v3.0.0` completes the Pure Cloud Gate architecture and ends v1/v2 split-brain:
it removes legacy v1 Actions audit modules, templates, wrappers,
`POST /policy-sync`, `REPO_POLICIES_JSON`, `sync-cloud`, and `migration_mirror`
(`-43,166` net LOC in `#1459` plus `-5,167` legacy workflows in `#1462`);
ships 1-click GitHub App Manifest provisioning (`code-mower app create`) and
worker pairing (`code-mower worker pair`); delivers Check Run finding
waiver/P2-graduation parity with sanitized fix hints and `solo`/`team`
structured findings defaults (`#1444`); enables native `.code-mower/policy.yml`
in `preflight`, solo-founder org `preset: solo` overrides (`#1457`), behind-main
ancestor base-SHA resolution in `worker`, and auto-filed P2 graduation
follow-up issues (`#1452`); and introduces path-scoped fast PR CI (`~2m48s`
vs `~8m`) plus nightly full-suite coverage, active-doc version drift checks
(`scripts/render_release.py --check`), and `release_metadata`-parameterized
release tests. See [v3.0.0 release notes](v300-release-notes.md) and
[v3.0.0 qualification](v300-qualification.md).
<!-- code-mower:historical:end -->

## Near-Term Roadmap

For the historical multi-model `v1.6.2` through `v2.0` strategy synthesis,
see [Code Mower v2 Strategy Synthesis And Roadmap](v2-strategy-synthesis.md).

### Next Milestone Roadmap (`v4.2.1` / `v4.2.x` / `v4.3.0`)

Following the completed **Code Mower `v4.2.0`** (`96b6aff2`,
[PR #1709](https://github.com/codemower-ai/code-mower/pull/1709)) rollout across
PyPI, GitHub Releases, Railway Cloud Gate (`owner/*` wildcards), the Mac Studio
worker host, local CLI, **CodeMower.com** (`05c2468`), and `9/9` zero-workflow
fleet repos (`0` failed in `code-mower doctor --fleet`), near-term priorities
focus on five sequenced milestones:

1. **Priority 1 — Urgent `v4.2.1` hardening sweep & trust-invariant P2
   graduation guard (`#1695`, `#1697`, `#1698`, `#1699`, `#1703`, `#1705`,
   `#1708`):** Immediately fix all **22 findings** across the 7 open P2
   follow-up issues (exact-HEAD validation, workspace containment, provider
   exclusion, false all-clear prevention, gate publisher trust, PEM redaction,
   and WIP/worktree resolution) before relying on Observe MCP for live
   Chief-of-Staff decisions. Harden the severity rubric and graduation rules so
   findings violating core trust invariants (author exclusion, exact-HEAD
   verification, authn/authz, workspace isolation, false complete coverage,
   secret exposure, and financial accounting integrity) are classified `P1` and
   never auto-graduated at `p2_round_limit`. Keep the `<= 600` LOC PR hard
   ceiling with `250–400` LOC as a planning target to leave room for fix-round
   regression tests.
2. **Compressed `v4.2.0` Observe MCP multi-clone pilot & immediate legacy
   dependency analysis (parallel):** Run the compressed days-not-weeks live
   pilot across T3 Code and Antigravity (preserving stale worktree fixtures
   during the pilot until `incomplete_coverage` is captured before cleanup) in
   parallel with immediate import/dependency decoupling analysis on retained
   modules (`context_prepare.py`, `cloud_client/operations.py`) so the ~16.6k
   LOC of frozen legacy code (`work_orders.py`, `board*.py`, `supervisor*.py`,
   `operator_store*.py`) can be deleted in dependency-ordered PRs (the `v4.2.1`
   Observe MCP pilot passed, so legacy Board retirement is now underway).
3. **Agent Coordination Phase 1 (`v4.2.x`, locked in
   [ADR: Vendor-Independent Agent Coordination Protocol](adr-agent-coordination.md)):**
   Workstation-local `fleet.json` `agents` map, read-only trusted-author marker
   parser (`identity_assurance: "advisory_tier_0"`), and 2 additive Observe
   tools (`mower_agent_inbox`, `mower_request_status`) under
   `schema_version: "1.1"`.
4. **Opt-in Advise MCP, Branch Reservations & Tier 1 Credentials (`v4.3.0`):**
   `--enable-advisory` async `mower_preflight` / `mower_council` / job controls
   (locked in [ADR: Code Mower MCP Server](adr-mcp-server.md)),
   create-only remote reservations (**Locked (Owner-Confirmed 2026-12-31):**
   vendor-independent `cm-claim/<task-id>` claim ref via GitHub Refs API
   `POST /repos/{owner}/{repo}/git/refs` failing closed with HTTP `422` across
   all vendors + `<vendor>/<task-id>` implementation branch preserving
   `CODE_MOWER_BUILDER:<vendor>`, validated by a cross-vendor simultaneous-claim
   golden test, with `>24h` staleness warning on zero changed files / no PR and
   owner-approved `doctor` cleanup),
   preview-first `--apply` coordination CLI helpers, and Tier 1 scoped builder
   credentials (opt-in for `solo`, default-recommended in `doctor` for `team`
   and `regulated`, with existing owner-directed decision rules unchanged; see
   [BYO-Orchestrator Architecture & Roadmap](byo-orchestrator-architecture.md)).
5. **Hosted Zero-Infra Audits & Managed Trial (Phase C2 M2–M4) -> Hosted
   `/api/mcp` (`v4.4.0`):** Build on the landed OSS `managed_reviewer/`
   scaffold (`#1694`, `#1700`, `#1702`) for ephemeral shadow-only pilot ->
   Observe-only Day-1 Replay -> invite/allowlist trial, followed by hosted
   Streamable HTTP `https://codemower.com/api/mcp` (`codemower.com v2.3.0`) and
   optional hosted coordination delivery adapters.

The completed `v4.2.0` release (`96b6aff2`,
[PR #1709](https://github.com/codemower-ai/code-mower/pull/1709)) and
CodeMower.com (`05c2468`) rollout passed `code-mower doctor --fleet` with zero
failures across all `9/9` zero-workflow repositories (`owner/*` wildcards active
on Railway Cloud Gate).

The completed `v4.1.1` release (`281ae0a0`,
[PR #1683](https://github.com/codemower-ai/code-mower/pull/1683)) rollout
passed `code-mower doctor --fleet` with zero failures across all `9/9`
zero-workflow repositories (`owner/*` wildcards active on Railway Cloud Gate).
The completed `v4.1.0` release (`0d260a4f`,
[PR #1676](https://github.com/codemower-ai/code-mower/pull/1676)) rollout
passed `code-mower doctor --fleet` with zero failures across all `9/9`
zero-workflow repositories (`owner/*` wildcards active on Railway Cloud Gate).
The completed `v4.0.0` release (`f9eec70d`, [PR #1657](https://github.com/codemower-ai/code-mower/pull/1657))
and CodeMower.com `v1.5.0` rollout passed `code-mower doctor --fleet` with zero
failures across all `8/8` zero-workflow repositories (`Pin: PASS`, `Protection: PASS`).
The completed `v3.7.0` release (`c457296d`,
[PR #1629](https://github.com/codemower-ai/code-mower/pull/1629)) and full
8-repo fleet rollout achieved zero failures in `code-mower doctor --fleet`
across `codex`, `claude`, and `antigravity` (`8/8` `Pin: PASS`, `8/8`
`Protection: PASS`). The completed `v3.6.0` release (`728bcbad`,
[PR #1620](https://github.com/codemower-ai/code-mower/pull/1620)) and 7-repo
fleet rollout passed `code-mower doctor --fleet` with zero failures. Closed [Epic #1596](https://github.com/codemower-ai/code-mower/issues/1596)
records the completed `v3.5.0` release (`9644acd3`,
[PR #1608](https://github.com/codemower-ai/code-mower/pull/1608)) and full
7-repo fleet rollout (`code-mower doctor --fleet`: zero failures across
`codex`, `claude`, and `antigravity`). Closed
[Epic #1574](https://github.com/codemower-ai/code-mower/issues/1574)
records the completed `v3.4.0` release (`72a20458`,
[PR #1592](https://github.com/codemower-ai/code-mower/pull/1592)) and full
7-repo fleet rollout (`code-mower doctor --fleet`: zero failures across
`codex`, `claude`, and `antigravity`). Closed
[Issue #1569](https://github.com/codemower-ai/code-mower/issues/1569)
records the completed `v3.3.1` patch release (`d017cb0d`,
[PR #1571](https://github.com/codemower-ai/code-mower/pull/1571)) and full
7-repo fleet rollout (`code-mower doctor --fleet`: zero failures across
`codex`, `claude`, and `antigravity`). Closed
[Epic #1545](https://github.com/codemower-ai/code-mower/issues/1545)
records the completed `v3.3.0` release (`17ec70cf`,
[PR #1562](https://github.com/codemower-ai/code-mower/pull/1562)) and full
7-repo fleet rollout (`code-mower doctor --fleet --skip-smoke`: zero failures).
Closed [Epic #1485](https://github.com/codemower-ai/code-mower/issues/1485)
records the completed `v3.2.0` release (`f77f6d23`,
[PR #1542](https://github.com/codemower-ai/code-mower/pull/1542)) and full
7-repo fleet rollout (`code-mower doctor --fleet`: zero failures). Closed
[Epic #1467](https://github.com/codemower-ai/code-mower/issues/1467)
records the completed `v3.1.0` release (`f0f84076`,
[PR #1483](https://github.com/codemower-ai/code-mower/pull/1483)) and full
7-repo fleet rollout (`code-mower doctor --fleet`: zero failures). Closed [Epic #1441](https://github.com/codemower-ai/code-mower/issues/1441)
records the completed `v3.0.0` release (`5595e483`,
[PR #1464](https://github.com/codemower-ai/code-mower/pull/1464)) and full
7-repo fleet rollout (`code-mower doctor --fleet`: zero failures). Closed
[Epic #1420](https://github.com/codemower-ai/code-mower/issues/1420) records
`v2.3.0` (`aea8b50b`, [PR #1438](https://github.com/codemower-ai/code-mower/pull/1438)).
Closed [Epic #1386](https://github.com/codemower-ai/code-mower/issues/1386)
records `v2.2.0` (`4820e59f`, [PR #1418](https://github.com/codemower-ai/code-mower/pull/1418)).
Closed [Epic #1384](https://github.com/codemower-ai/code-mower/issues/1384)
records `v2.1.0` (`e7a92096`). Closed [Epic #1160](https://github.com/codemower-ai/code-mower/issues/1160)
records `v2.0.0` (`aaafa183`).

### Completed Historical Milestones (`v1.4.0`–`v1.5.0`)

`v1.4.0`, `v1.4.1` and `v1.4.2` are released and their published artifacts are
immutable. The agreed sequence from the stabilization epic ran as follows:

1. **Done.** All seven `v1.4.0` stabilization implementation children were
   accepted on main, plus
   [#974](https://github.com/codemower-ai/code-mower/issues/974) evidence
   verification. #963 was accepted through the #990/#991/#992 replacement stages
   and final PR #997 integration, not the unaccepted #989 draft.
2. **Done.** Graphify shipped together with those fixes as `v1.4.1`, closing
   release [#915](https://github.com/codemower-ai/code-mower/issues/915).
3. **Done.** Board shipped as `v1.4.2` from release commit `55339bf`, closing
   release [#952](https://github.com/codemower-ai/code-mower/issues/952). The
   included work is
   [#935](https://github.com/codemower-ai/code-mower/issues/935) and
   [#961](https://github.com/codemower-ai/code-mower/issues/961), delivered by
   PRs #956, #957, #999, #1000, #1001, #1002 and #1003. Issue
   [#951](https://github.com/codemower-ai/code-mower/issues/951)'s bounded
   hosted Devin canary was not claimed by this release; it later completed
   during v1.5.1 qualification and #951 is closed.
4. **Released.** Supervised Slack is the `v1.5.0` work
   ([#903](https://github.com/codemower-ai/code-mower/issues/903) /
   [#923](https://github.com/codemower-ai/code-mower/issues/923)). The
   preceding sequence and implementation are complete. Authoritative observed
   acceptance, publication and canonical reinstall evidence belongs on #923 and
   the GitHub Release rather than in this immutable source page.

Devin support is a bounded builder qualification only: a maintained local CLI
builder lane and the exact PR-bound hosted work-order library seam. Hosted
dispatch has no packaged CLI command. Devin review stays informational and
Devin is not a qualified peer orchestrator.

Source role-policy enforcement
([#975](https://github.com/codemower-ai/code-mower/issues/975)) separates role
qualification, transport capability, repository policy, and runtime readiness.
It rejects an unqualified Devin orchestrator before lease or session writes and
checks bounded hosted builder admission before new work. See
[Participant Qualification](participant-qualification.md). These are main-line
stabilization changes that shipped in `v1.4.1`. Effective-authority rendering
([#955](https://github.com/codemower-ai/code-mower/issues/955)) was accepted
through PR #988;
neither is part of the immutable `v1.4.0` artifact, and both are part of the
published `v1.4.1` artifact.

Each phase below was an independently gated epic rather than one cross-cutting
implementation PR. All four phases are release history.

### 1. Accepted `v1.4.0` Stabilization -- shipped in `v1.4.1` ([#979](https://github.com/codemower-ai/code-mower/issues/979))

Seven accepted implementation units plus one evidence verification, all merged
and carried into the published `v1.4.1` artifact:

- accurate advertised commands and live roadmap docs
  ([#965](https://github.com/codemower-ai/code-mower/issues/965));
- optional review defaults
  ([#967](https://github.com/codemower-ai/code-mower/issues/967));
- role-specific qualification and admission
  ([#975](https://github.com/codemower-ai/code-mower/issues/975));
- effective-authority and migration reporting
  ([#955](https://github.com/codemower-ai/code-mower/issues/955)), after #975;
- quiescent, capable, consistent takeover
  ([#962](https://github.com/codemower-ai/code-mower/issues/962));
- contributor lineage and reviewer exclusion
  ([#963](https://github.com/codemower-ai/code-mower/issues/963)), after #962
  and #975; and
- independent operational acceptance evidence
  ([#976](https://github.com/codemower-ai/code-mower/issues/976)).

#962 ran before #963 where handoff and provenance files overlapped. #974 was
evidence-only verification of existing hosted aggregate freshness; a confirmed
hosted defect would have become a separately recorded implementation child and
its own hosted PR rather than an assumed fix.

### 2. Graphify Repository Context -- foundation in `v1.4.0`, qualified integration in `v1.4.1` ([#902](https://github.com/codemower-ai/code-mower/issues/902) / release [#915](https://github.com/codemower-ai/code-mower/issues/915))

Graphify is a repository-context provider beside Coworker, not a participant.
The [evaluation record](graphify-evaluation.md) closed
[#876](https://github.com/codemower-ai/code-mower/issues/876) with an adopt
decision, and `code-mower context-graph`, described in the
[lifecycle record](context-graph-lifecycle.md), closed
[#913](https://github.com/codemower-ai/code-mower/issues/913). The query/packet
implementation ([#914](https://github.com/codemower-ai/code-mower/issues/914),
accepted through PR #982) consumes
a pinned structured JSON contract and generates bounded impact, dependency,
symbol, and related-test packets in one shape for Claude, Codex, and Devin.
Release #915 shipped that accepted source and stabilization baseline as
`v1.4.1`, completing the release-specific comparative scorecard, campaign,
Board, and fresh aggregate evidence as part of that closeout.

The published `v1.4.2` package carries that originally shipped integration
unchanged. Installation stays opt-in and outside the base dependency set, no
command requires an index to exist, and Code Mower owns refresh policy rather
than parsing human-oriented MCP prose. See
[Optional Graphify Setup](graphify-setup.md) for the current ramp-up flow.

Real-pilot compatibility fixes have since merged to `main` in
[PR #1007](https://github.com/codemower-ai/code-mower/pull/1007): a bounded
provider-manifest reader separate from the compact generation-manifest bound,
explicit refusal of an oversized provider manifest, `doc_ref` nodes as declared
non-code exclusions, and JavaScript/TypeScript test-convention and `imports`
recognition in `related_tests`. They are included in v1.5.0 together with #1031 readiness/query parity;
the historical `v1.4.2` package does not contain them. The
accepted `0.9.58` provider pin is unchanged. Because a published generation is
never rewritten in place, upgrading Code Mower repairs no generation already
built -- but only the generations those compatibility gaps actually affected
need rebuilding. A generation they left `partial`, most often an older partial
frontend generation, must be rebuilt explicitly with
`code-mower context-graph refresh`; one `code-mower context-graph status --json`
already reports usable does not.

### 3. Board Clarity And Session Visibility -- shipped in `v1.4.2` ([#945](https://github.com/codemower-ai/code-mower/issues/945) / release [#952](https://github.com/codemower-ai/code-mower/issues/952))

Board is complete at release commit `55339bf`.
[#935](https://github.com/codemower-ai/code-mower/issues/935) was completed by
[PR #973](https://github.com/codemower-ai/code-mower/pull/973). The work-first
Now/Timeline/Releases/Health views arrived in
[PR #1000](https://github.com/codemower-ai/code-mower/pull/1000), the frozen
provider-neutral observation contract and existing-data hierarchy in
[PR #956](https://github.com/codemower-ai/code-mower/pull/956) and
[PR #957](https://github.com/codemower-ai/code-mower/pull/957), exact local
work observations in
[PR #999](https://github.com/codemower-ai/code-mower/pull/999),
provider-neutral remote lifecycle observations in
[PR #1002](https://github.com/codemower-ai/code-mower/pull/1002), and
persistent Board services with stale-keepalive rejection during release restart
in [PR #1001](https://github.com/codemower-ai/code-mower/pull/1001), closing
issue [#961](https://github.com/codemower-ai/code-mower/issues/961).
Issue [#951](https://github.com/codemower-ai/code-mower/issues/951)'s
integrated qualification code -- independent head-bound evidence and
session-visibility composition -- landed in
[PR #1003](https://github.com/codemower-ai/code-mower/pull/1003).
Release [#952](https://github.com/codemower-ai/code-mower/issues/952) shipped
that baseline through
[PR #1006](https://github.com/codemower-ai/code-mower/pull/1006) and is closed.
It added no cloud field.

#951's bounded hosted Devin canary was not claimed by v1.4.2. It later completed
under the explicit v1.5.1 qualification cap, and #951 is closed.

Board is a read model over one closed local observation model. Missing or stale
evidence stays explicitly unknown or last-observed; Board never infers runtime
activity from a label, provider name, PID, PR author, lease, or command-line
prose. The legacy persistent Board launchd service on macOS (documented for
reference in [Board Service Lifecycle](board-service-lifecycle.md)) and the
local Board CLI are retired in favor of `code-mower mcp serve` (Observe MCP)
and <https://codemower.com/app>.

### 4. Supervised Slack Task And Status Interaction -- source implementation complete for `v1.5.0` ([#903](https://github.com/codemower-ai/code-mower/issues/903) / release [#923](https://github.com/codemower-ai/code-mower/issues/923))

Slack is an interaction channel, not an orchestrator. A real qualified Codex or
other separately qualified supervisor controls bounded hosted work; v1.5.0's
accepted basic path uses Codex. Missing supervisor readiness
blocks dispatch, and selecting a provider never promotes its role. Ingress
foundations [#916](https://github.com/codemower-ai/code-mower/issues/916) and
[#917](https://github.com/codemower-ai/code-mower/issues/917) are merged and
shipped in `v1.4.0`.
The v1.5.0 public package includes the basic setup/doctor runbook (#1024),
qualified-supervisor v2 contract and checkpointed clarification/fix semantics.
The authorized private implementation provides OAuth, durable inbox/outbox,
policy bindings and the hosted supervisor bridge. #918 qualifies private
administration/readiness; #920 consumes the immutable candidate to obtain one
accepted completion and one accepted confirmed cancellation under an explicit
numeric cap while preserving every attempt and reservation; #923 records the
tag, publication and independent reinstall evidence.
The v1.6.0 source adds capability-gated, metadata-only lifecycle summaries to
the local Board and optional cloud emitter. Slack-to-Board links and rich UX
remain deferred. Slack consumes the durable lifecycle instead of scraping
terminal or Board output and carries no raw private context or private reviewer
findings.

The source implementation and qualification contract are complete. This
statement covers the basic v1.5.0 interaction boundary.
Consult #923 and the GitHub Release for the observed v1.5.0 lifecycle, canary,
publication and canonical reinstall state.

## Delivery Order

1. **Done.** `v1.4.0` stabilization completed on main: the seven #979
   implementation PRs plus the #974 evidence verification.
2. **Done.** Graphify shipped together with those fixes as `v1.4.1` through
   #915, after #914.
3. **Done.** Board shipped as `v1.4.2` through #952, after #961 and #951's
   merged local-evidence code.
4. **Done.** The supervised Slack runtime and release contract shipped in
   v1.5.0. #923 and the GitHub Release are the authoritative record of lifecycle
   evidence, capped canary outcomes, publication and reinstall.

Elapsed time, implementation difficulty, or an open draft PR never changes this
release order. Merged fixes count as on main until a later published package is
verified to contain them; #935/#973 and the phase-3 Board PRs are now verified
in the published `v1.4.2` artifact, while the merged Graphify compatibility
fixes in [PR #1007](https://github.com/codemower-ai/code-mower/pull/1007) are included in `v1.5.0`
together with the #1029 search-readiness check from merged PR #1031. That check makes `status` and
`connection-status` report `search` from the installed query reader, so a
current generation the reader cannot consume is reported as a reader mismatch
with an upgrade action rather than as searchable.

Each child issue should produce one reviewable PR with one branch writer,
independent current-head review, the normal gate, and package-level validation.
The roadmap issue and epics track the work; they should not become umbrella
implementation PRs.

## Documentation Ownership

Current OSS install, operation, privacy, and protocol documentation belongs in
this repository. Release-specific notes and completed planning records are
historical and must not be used as current installation instructions. Private
CodeMower.com deployment, OAuth, database, DNS, and service-secret procedures
belong in the hosted-service repository.

`README.md`, `docs/install.md`, `docs/try-in-10-minutes.md`,
`docs/upgrade-existing-repo.md`, `docs/quickstart.md`, and this page are the
maintained current-release entry points. Versioned release notes,
qualification contracts, runbooks, archived rehearsals, and transcripts retain
their original pins as historical evidence. When the two conflict, follow the
current-release entry points and file the mismatch as documentation drift.
