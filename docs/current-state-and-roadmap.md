# Code Mower Current State And Roadmap

This page is the short source of truth for the public OSS package and its
near-term product direction. Release-specific history belongs in the
[changelog](../CHANGELOG.md) and [release-history index](release-history.md).

## Product Position

Code Mower is a supervised operating layer for teams using multiple AI coding
agents. It coordinates roles and evidence around the tools rather than hiding
provider differences:

- the hosting agent is the default orchestrator;
- one builder owns each branch;
- independent reviewers evaluate the current pull-request head;
- repository policy decides which reviews can affect merge readiness; and
- optional context providers supply evidence without gaining build, review,
  tracker-write, or merge authority.

The product is useful without CodeMower.com. Cloud sharing is optional and
dry-run-first.

## Current Source And Published Baseline

This source defines Code Mower `v1.14.0`, with package spec
`code-mower==1.14.0`. Confirm the release tag on GitHub Releases and the package
version on the selected index before using an index install command; source
version and publication state are separate facts. `v1.12.0` remains the latest
published baseline on canonical PyPI and GitHub until `v1.14.0` publication
completes. Observed `v1.12.0` evidence (`3db67b2a`) is recorded on the
[v1.12.0 GitHub Release](https://github.com/codemower-ai/code-mower/releases/tag/v1.12.0)
and [release issue #1279](https://github.com/codemower-ai/code-mower/issues/1279).
The immutable [v1.14.0 release notes](v1140-release-notes.md),
[qualification contract](v1140-qualification.md), and
[release runbook](v1140-release-runbook.md) define the `v1.14.0` acceptance
contract tracked in [release issue #1306](https://github.com/codemower-ai/code-mower/issues/1306)
(intentionally skipping `v1.13`). The next planned minor release after
`v1.14.x` is `v1.15.0` (Epic [#1159](https://github.com/codemower-ai/code-mower/issues/1159)).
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
| Default participants | Claude Code and Codex |
| Participant selection | `init --interactive` or `init --with` |
| Session orchestration | Host-led operating brief and local lease; the command does not launch every provider |
| Qualified session hosts | Codex, Claude Code, Cursor, and Antigravity (owner-directed) |
| Other recognized participants | Grok Bot and Muse retain existing host policy; Devin orchestration is ineligible under default source role admission unless explicitly owner-overridden on a capable transport |
| First-class local builders | Codex and Claude; maintained Devin builder lane is opt-in |
| Hosted builders | Explicit provider-specific dispatch and provenance; no implicit trust or merge authority |
| Merge-eligible reviewers | Codex and Claude after repository setup and calibration |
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

The supported first-use sequence is:

1. Install one pinned Code Mower command using the path appropriate to the
   machine.
2. Preview `code-mower init --easy`.
3. Generate reviewable output with `--apply`.
4. Run `code-mower doctor --adoption --repo OWNER/REPO`.
5. Open a small setup PR and run the Codex and Claude audits manually.
6. Add automation tokens, recurring builder dispatch, and promoted merge policy
   only after the manual loop works.

Use [Install And Bootstrap](install.md) for exact commands and
[Try Code Mower In 10 Minutes](try-in-10-minutes.md) for the first audited PR.
Existing repositories should inspect setup drift before copying new generated
files; see [Upgrade An Existing Repository](upgrade-existing-repo.md).

Published-release evidence belongs on the corresponding GitHub release and
release PR. Maintainers can reproduce the package path with the
[First-User Install Rehearsal](first-user-install-rehearsal.md).

## Local And Cloud Boundaries

Local runners hold source code, diffs, worktrees, provider credentials, raw
provider output, and private context. Generated GitHub files coordinate labels,
comments, checks, and workflow entrypoints.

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
- Private Coworker delivery is limited to explicitly approved Claude, Codex, and
  Devin roles.
- Graphify's bounded provider foundation shipped in v1.4.0; its complete
  qualified integration, scorecard and query behavior shipped in v1.4.1. It
  remains optional and has no default dependency.
- Slack in v1.14.0 retains one private workspace with explicit member, repository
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

## Current Release And `v1.14.0`

`v1.12.0` is released and remains the current published package until `v1.14.0`
completes qualification and publication. `v1.12.0` upgraded the Antigravity CLI
audit runner to `agy 1.5.30` with Google-family model pinning, added the opt-in
Antigravity lane to local `preflight` and `replay`, wired opt-in
`CODE_MOWER_DELTA_CONTEXT` and structured delta findings, surfaced loud
`*_BOT_AUTHORS` `clear-stale` warnings and automatic human-owner upgrade checks,
and hardened `local-cli-audit.yml`, `p2_gate_bridge.py`, and `p2_cap.py`
([PR #1286](https://github.com/codemower-ai/code-mower/pull/1286),
[#1279](https://github.com/codemower-ai/code-mower/issues/1279),
[v1.12.0 GitHub Release](https://github.com/codemower-ai/code-mower/releases/tag/v1.12.0)).

The `v1.14.0` minor source line (intentionally skipping `v1.13`) adds unified
reusable PR operations (`pr_ops.py`, `.github/workflows/code-mower-pr-ops-reusable.yml`,
and the 22-line caller;
[PR #1297](https://github.com/codemower-ai/code-mower/pull/1297) at `a16cc8b5`)
and `code-mower upgrade --to-thin-reusable` fleet workflow migration
([PR #1304](https://github.com/codemower-ai/code-mower/pull/1304) at `fbc02357`;
follow-up [#1305](https://github.com/codemower-ai/code-mower/issues/1305)),
adds `code-mower agent sync-rules` with `~/.grok/` support, headless
audit-runner guards, and Grok Bot guardrails
([#1290](https://github.com/codemower-ai/code-mower/issues/1290) /
[PR #1296](https://github.com/codemower-ai/code-mower/pull/1296) at `4ae1b704`),
unifies the Cursor -> Grok Build vendor family in `vendor_families.py` and
`github_app/reconciler.py` with `@Build` mentions
([#1247](https://github.com/codemower-ai/code-mower/issues/1247),
[#1291](https://github.com/codemower-ai/code-mower/issues/1291) /
[PR #1294](https://github.com/codemower-ai/code-mower/pull/1294) at `d1e7404d`,
[PR #1303](https://github.com/codemower-ai/code-mower/pull/1303) at `05022137`),
hardens Hosted Cloud Gate `/livez` boot resilience, per-repo `shadow`/`active`
single-writer modes, `code-mower/gate-shadow`, `gate.publisher` deferral,
`decisions.extract_audit_findings()` JSON waiver parsing, and `doctor`
dual-writer checks
([PR #1293](https://github.com/codemower-ai/code-mower/pull/1293) at `b42a77ff`,
[PR #1303](https://github.com/codemower-ai/code-mower/pull/1303) at `05022137`),
hardens P2 cap CI discovery, serialized graduation, `checks: read` thin
callers, and `audit.protected_paths` Round-6 owner check-in
([PR #1295](https://github.com/codemower-ai/code-mower/pull/1295) at `800cd466`),
enables Claude sanitized read-only snapshot delta rounds and Antigravity
`--effort` / `--delta-context-file` hooks
([PR #1298](https://github.com/codemower-ai/code-mower/pull/1298) at `bc93de55`),
adds the non-blocking Mac Studio Antigravity shadow audit workflow
([PR #1285](https://github.com/codemower-ai/code-mower/pull/1285) at `2dce1648`,
[PR #1287](https://github.com/codemower-ai/code-mower/pull/1287) at `9c696351`),
curates `FIRST_USER_COMMANDS` and removes 4 dead workflow templates
([PR #1292](https://github.com/codemower-ai/code-mower/pull/1292) at `2d9a1ffb`),
and makes `AGENTS.md` and `CONTRIBUTING.md` vendor-agnostic
([PR #1302](https://github.com/codemower-ai/code-mower/pull/1302) at `b7b02126`).

[Release issue #1306](https://github.com/codemower-ai/code-mower/issues/1306)
is the live tracker for `v1.14.0`. After the release PR merges, `#1306`
serializes one immutable candidate build, qualification, soak decision, two
independent installation or upgrade passes, exact-head release audits,
publication, and canonical reinstall. The
`v1.6.x`/`v1.7.0`/`v1.8.0`/`v1.9.0`/`v1.10.0`/`v1.11.0`/`v1.11.1`/`v1.11.2`/`v1.12.0`
hosted and Slack evidence is revalidated because `v1.14.0` does not change
those contracts. The next planned minor release after `v1.14.x` is `v1.15.0`
(Epic [#1159](https://github.com/codemower-ai/code-mower/issues/1159)).

## Near-Term Roadmap

For the multi-model `v1.6.2` through `v2.0` strategy synthesis, `#1096` re-scope
direction, and phased execution plan, see
[Code Mower v2 Strategy Synthesis And Roadmap](v2-strategy-synthesis.md).

### Active `v1.14.0` And Post-`v1.14.0` (`v1.15`+) Epics

1. **`v1.14.0` minor release preparation and qualification ([#1306](https://github.com/codemower-ai/code-mower/issues/1306)):**
   Unified reusable PR ops (`pr_ops.py`, `code-mower-pr-ops-reusable.yml`, and
   `code-mower upgrade --to-thin-reusable` fleet workflow migration in
   `#1297` at `a16cc8b5` and `#1304` at `fbc02357`), `code-mower agent sync-rules`
   (`#1296` at `4ae1b704`), unified `vendor_families.py` Cursor -> Grok Build
   author-exclusion and reconciler wiring (`#1294` at `d1e7404d`, `#1303` at
   `05022137`), Hosted Cloud Gate `/livez`, per-repo `shadow`/`active` modes,
   `gate.publisher` deferral, JSON waiver parsing, and `doctor` dual-writer
   check (`#1293` at `b42a77ff`, `#1303` at `05022137`), P2 cap CI discovery,
   serialized graduation, and `audit.protected_paths` Round-6 owner check-in
   (`#1295` at `800cd466`), Claude bounded-snapshot delta mode and Antigravity
   `--effort` / `--delta-context-file` hooks (`#1298` at `bc93de55`), Mac Studio
   Antigravity shadow audit workflow (`#1285` at `2dce1648`, `#1287` at
   `9c696351`), curated CLI front-door commands and dead template cleanup
   (`#1292` at `2d9a1ffb`), and vendor-agnostic `AGENTS.md` / `CONTRIBUTING.md`
   (`#1302` at `b7b02126`) are tracked for qualification and publication in
   [#1306](https://github.com/codemower-ai/code-mower/issues/1306)
   (intentionally skipping `v1.13`). The next planned minor release line after
   `v1.14.x` is `v1.15.0` (Epic [#1159](https://github.com/codemower-ai/code-mower/issues/1159)).
2. **`v1.7.0` Single-Tenant Operator Epic ([#1096](https://github.com/codemower-ai/code-mower/issues/1096), open):**
   - **Contract frozen (`#1085` closed / [PR #1101](https://github.com/codemower-ai/code-mower/pull/1101) merged):**
     [Operator contract v1](operator-contract-v1.md) freezes the authority,
     work lifecycle, singleton lease/fencing, durable intent, recovery,
     budget, provider qualification, and metadata-only projection boundary.
   - **Merged on `main` for `v1.7.0`:** GitHub App service credentials and
     DB-free event reconciliation ([#1088](https://github.com/codemower-ai/code-mower/issues/1088) / [PR #1170](https://github.com/codemower-ai/code-mower/pull/1170))
     and Linux container packaging + `doctor --container` ([#1086](https://github.com/codemower-ai/code-mower/issues/1086) / [PR #1187](https://github.com/codemower-ai/code-mower/pull/1187)).
   - **Deferred/follow-on child issues (`#1087`, `#1089`–`#1095`):**
     durable store and restart recovery ([#1087](https://github.com/codemower-ai/code-mower/issues/1087)),
     private remote Board projection ([#1089](https://github.com/codemower-ai/code-mower/issues/1089)),
     observe-only shadow mode ([#1090](https://github.com/codemower-ai/code-mower/issues/1090)),
     bounded supervised active mode ([#1091](https://github.com/codemower-ai/code-mower/issues/1091)),
     Codex and Claude service-mode supervisors ([#1092](https://github.com/codemower-ai/code-mower/issues/1092)),
     Devin deterministic CLI/hosted transports and peer qualification
     ([#1093](https://github.com/codemower-ai/code-mower/issues/1093),
     [#1094](https://github.com/codemower-ai/code-mower/issues/1094)), and
     `v1.7.0` release qualification ([#1095](https://github.com/codemower-ai/code-mower/issues/1095) / [#1194](https://github.com/codemower-ai/code-mower/issues/1194)).
   - **Dependency boundary & accepted re-scope:** All runtime work consumes the
     released `v1.6` contracts and the frozen [Operator contract v1](operator-contract-v1.md).
     Per accepted [ADR-1096](adr-1096-operator-rescope.md) ([PR #1146](https://github.com/codemower-ai/code-mower/pull/1146))
     and [Code Mower v2 Strategy Synthesis And Roadmap](v2-strategy-synthesis.md),
     the `v1.7` re-scope prioritizes shipping `#1088` first as a DB-free
     resident GitHub App webhook + periodic polling reconciliation gate
     evaluator publishing `code-mower/gate`, alongside a read-first MCP server
     and one Linux ACP container, while deferring Check Run migration and
     durable state (`#1087`, `#1089`–`#1091`) to `v1.8` behind explicit contract
     revisions and `v1.7` pilot evidence.
3. **Optional `v1.7` ACP Builder And Reviewer Integration Epic ([#1114](https://github.com/codemower-ai/code-mower/issues/1114), open):**
   - **Dependency boundary:** ACP is an optional lane transport aligned with
     `#1085` / [PR #1101](https://github.com/codemower-ai/code-mower/pull/1101)
     that can progress alongside Operator foundations once shared contracts are
     stable. It does not replace qualified native Codex, Claude, or Devin
     transports, and Factory Droid or Qwen compatibility does not promote them
     as orchestrators or merge-authority reviewers.
   - **Merged on `main` for `v1.7.0`:** shared Python ACP v1 stdio client and
     capability negotiation ([#1115](https://github.com/codemower-ai/code-mower/issues/1115) / [PR #1169](https://github.com/codemower-ai/code-mower/pull/1169))
     and validated Code Mower results with sanitized Board/usage telemetry
     ([#1116](https://github.com/codemower-ai/code-mower/issues/1116) / [PR #1171](https://github.com/codemower-ai/code-mower/pull/1171)).
   - **Open child issues (`#1117`–`#1118` open):**
     bounded Factory Droid and Qwen compatibility pilots ([#1117](https://github.com/codemower-ai/code-mower/issues/1117)),
     and pinned registry onboarding with doctor checks ([#1118](https://github.com/codemower-ai/code-mower/issues/1118)).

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
prose. `code-mower board service` keeps one Board running as a supervised
launchd service on macOS and refuses every other platform; see
[Board Service Lifecycle](board-service-lifecycle.md).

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
