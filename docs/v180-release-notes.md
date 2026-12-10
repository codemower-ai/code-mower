# Code Mower v1.8.0 Release Notes

v1.8.0 delivers the Wave 2 adoption, governance, and audit-execution milestone
on top of v1.7.0: PR-side `CODE_MOWER_BUILDER:<vendor>` commit-trailer
author-exclusion, single-command `code-mower upgrade` with custom workflow
preservation, canonical `.code-mower/AGENT_RULES.md` plus an optional thin
reusable `workflow_call` gate, live stateful `--delta-context` re-auditing with
path-aware `solo`/`team`/`regulated` policy profiles, pre-baked read-only
execution-capable audit sandboxes (`execution_sandbox.py`), zero-setup local
retroactive PR replay (`code-mower replay --last N`) with an offline
cross-vendor calibration benchmark engine, durable SQLite operator store with
fenced idempotency ledger and observe-only `ShadowOperator`, pinned ACP
registry caching with drift detection, and advisory PR-size `doctor`
guardrails. It preserves the existing v1.7 privacy, Slack, Board, Graphify,
and hosted-service boundaries.

## What changed

- **PR-side commit-trailer author exclusion (#1206, #1209).**
  Enforces cross-vendor author exclusion directly from
  `CODE_MOWER_BUILDER:<vendor>` commit trailers in the PR-side gate and audit
  workflows, closing the branch-prefix gap when builders use arbitrary topic
  branches.
- **Single-command `code-mower upgrade` (#1207, #1213).**
  Adds `code-mower upgrade` to refresh existing repositories in one command
  while preserving custom workflow permissions, App-token bindings, wrappers,
  and lane documentation. Uses SHA-256-verified historical workflow baselines
  (`templates/upgrade_workflow_baselines.json`) and symmetric fail-closed
  structural diffing in both PyYAML and pure-stdlib modes.
- **Canonical `.code-mower/AGENT_RULES.md` and thin reusable gate workflow (#1208, #1215).**
  Emits a single canonical `.code-mower/AGENT_RULES.md` file (`agent_rules.py`)
  so multiple AI coding tools share one repo-level rule source without
  divergent instruction files, and introduces an optional thin reusable
  `workflow_call` gate (`.github/workflows/code-mower-gate-reusable.yml`) for
  minimal repository workflow maintenance.
- **Live stateful delta re-auditing and path-aware policy profiles (#1176, #1196, #1198, #1199, #1210, #1216).**
  Activates `--delta-context` stateful delta re-auditing on live audit lanes
  (`delta_audit.py`) with convergence telemetry, alongside configurable
  `solo`, `team`, and `regulated` path-aware blocker policy profiles
  (`policy_profiles.py`).
- **Pre-baked execution-capable read-only audit sandbox (#1086, #1211, #1217).**
  Adds `execution_sandbox.py`, container layer support, and
  `docs/execution-sandbox.md` so self-hosted audit runners can execute test
  suites safely inside read-only workspaces with isolated ephemeral scratch
  storage.
- **Zero-setup local retroactive PR replay and cross-vendor calibration benchmark (#1178, #1203, #1212, #1214).**
  Adds `code-mower replay --last N` (`replay.py`) so teams can evaluate Code
  Mower locally against recent repository PRs before wiring GitHub Actions,
  plus an offline cross-vendor reviewer calibration and orthogonality benchmark
  engine (`calibration_benchmark.py`) and sanitized findings in
  `docs/calibration-results.md`.
- **Durable operator store, observe-only `ShadowOperator`, pinned ACP registry, and PR-size guardrails (#1087, #1089, #1118, #1179, #1197, #1200–#1202, #1204–#1205).**
  Adds the durable SQLite operator store, singleton lease, fenced idempotency
  ledger, retention prune, redacted export, and rollback rehearsal
  (`operator_store.py`, `operator_store_ops.py`); observe-only
  `ShadowOperator` cycle and private Board lifecycle projection
  (`shadow_operator.py`); pinned ACP registry parser, bounded offline cache,
  lock records, and drift detection (`acp/registry.py`); advisory PR-size and
  complexity `doctor` guardrails with stacked-PR guidance (`pr_budget.py`);
  and documented Codex provenance and pre-push peer review conventions
  (#1204).

## Upgrade

After publication, upgrade one stable tool environment and refresh existing
repositories with `code-mower upgrade`:

```bash
uv tool install --python 3.12 --reinstall --refresh-package code-mower \
  code-mower==1.8.0
code-mower --version
code-mower upgrade --pin v1.8.0 --dry-run
code-mower doctor --adoption --repo OWNER/REPO --concise
```

Review `code-mower upgrade --pin v1.8.0 --dry-run` and retain `--pin v1.8.0`
when applying (`code-mower upgrade --pin v1.8.0`) so repositories pinned to an
earlier release advance to `v1.8.0` while repository-specific permissions,
App-token bindings, wrappers, and docs remain intact. Auto-merge remains off
until the repository owner adds the configured label to a PR. Optional extras
(`[acp]`, `[github-app]`, `[coworker]`) remain opt-in and outside the base
dependency set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.7.0 upgrade and disposable rollback, PR-side
commit-trailer author exclusion, `code-mower upgrade` baseline and structural
preservation, canonical `.code-mower/AGENT_RULES.md` and thin reusable gate,
live `--delta-context` and `solo`/`team`/`regulated` policy profiles,
execution-capable read-only audit sandbox, `code-mower replay` and offline
calibration benchmark, durable operator store and observe-only `ShadowOperator`,
pinned ACP registry, PR-size doctor guardrails, release-event `resolve-run`
binding, independent exact-head review, publication without rebuilding, and
canonical reinstall. See the
[v1.8.0 qualification contract](v180-qualification.md).
