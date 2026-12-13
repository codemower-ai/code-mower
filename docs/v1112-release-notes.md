# Code Mower v1.11.2 Release Notes

v1.11.2 is a targeted patch release on top of v1.11.1
(`cac9645cf38e272e58774c23288fbad577ea882b`) enforcing single-owner workflow
separation between `agent-pr-labeler`, `clear-stale`, and
`local-audit-request`, eliminating the three-way `pull_request: synchronize`
race, adding fallback matching for existing `builder:*` labels on non-prefixed
branches, scoping `code-mower-local-review` dispatches by optional `lane`, and
maintaining zero-override `v1.6.1`/`v1.6.2`/`v1.8.0`/`v1.11.0`/`v1.11.1`
upgrades (#1264, #1267 at `d6db8ff5`; deferred edge cases tracked in #1270).
It preserves the existing v1.11.1 standalone P2 graduation, GitHub App actor
resolution, delta fix-round audit, companion-bot scaffolder, GraphQL
`timelineItems` override, privacy, Slack, Board, Graphify, runner-management,
thin-profile, and hosted-service boundaries.

## What changed

- **Single-owner `agent-pr-labeler` with `builder:*` fallback matching and configurable author-exclusion (#1264, #1267).**
  Extends `_agent_pr_label_rules()` in `src/code_mower/init.py` to emit rules
  for lanes configured in `builder_identity.labels` alongside
  `branch_prefixes`, threads `merge_authority_excludes_author` into
  `CODE_MOWER_AGENT_PR_EXCLUDE_AUTHOR` and `review_hygiene` clear-stale lane
  membership into `CODE_MOWER_AGENT_PR_CLEAR_STALE_LANES_JSON`, and updates
  `src/code_mower/templates/workflows/code-mower-agent-pr-labeler.yml.j2` (and
  `.github/workflows/code-mower-agent-pr-labeler.yml`) so `Plan agent labels`
  matches `branch_prefixes` first and falls back to case-insensitive matching
  against existing PR `builder:*` labels (including aliases such as
  `builder:grok-bot`) on non-prefixed branches (`agy/*`, `feat/*`, `fix/*`)
  while honoring `merge_authority_excludes_author`. For lanes managed by a
  SHA-aware `clear-stale` workflow, `agent-pr-labeler` never removes terminal
  `done`/`blocked` labels and adds `needs-*` only when none of `needs-*`,
  `done`, or `blocked` exist (checking live labels case-insensitively with
  `grep -Fixq`); for lanes without a `clear-stale` workflow, it preserves
  legacy re-arming on `synchronize` and `reopened` (removing stale terminal
  labels before adding `needs-*`); and it skips the Apply step whenever no
  label additions or removals are planned.
- **`[synchronize, reopened]` `clear-stale`, per-lane `local-audit-request`, and lane-scoped `code-mower-local-review` dispatches (#1264, #1267).**
  Updates `review-clear-stale.yml.j2` and
  `.github/workflows/{claude,codex}-clear-stale.yml` to trigger on
  `[synchronize, reopened]` so `clear-stale` is the sole SHA-aware owner of
  stale terminal-label cleanup on both push and reopen; updates
  `local-audit-request.yml(.j2)` to trigger on
  `[opened, reopened, synchronize, labeled]` with job-level per-lane
  concurrency (`code-mower-local-audit-request-${pr}-${head_sha}-${lane || 'all'}`);
  scopes `code-mower-local-review` dispatches with optional
  `client_payload.lane` from `clear_stale.py` and from
  `local-audit-request.yml(.j2)` on `labeled` events, validated in
  `audit_publication.py prepare-review` (mirrored to
  `tools/audit_publication.py`) as `requested_lane` and honored in
  `self-hosted-local-audit.yml.j2` / `.github/workflows/local-cli-audit.yml`
  to prevent duplicate matrix runs; keeps `--dispatch-workflow` deduplicated
  strictly to `requeue_added` or `dispatch_recovery`; and restricts
  `clear_stale.py` deferral (`_local_audit_request_covered_event`) strictly to
  fresh `pull_request_target` attempt-1 `code-mower-local-review` events where
  `needs-*` was already present in the webhook `event.pull_request.labels`
  snapshot, preserving fallback dispatch when the snapshot lacked `needs-*` or
  a custom dispatch event name is configured.
- **Zero-override `v1.6.1`/`v1.6.2`/`v1.8.0`/`v1.11.0`/`v1.11.1` workflow upgrades (#1264, #1267).**
  Records reverse baselines across all four touched workflow templates
  (`code-mower-agent-pr-labeler.yml.j2`, `local-audit-request.yml.j2`,
  `review-clear-stale.yml.j2`, and `self-hosted-local-audit.yml.j2`) in
  `src/code_mower/templates/upgrade_workflow_baselines.json`, reconstructs
  legacy prefix-only `agent_pr_rules_json` when rendering
  pre-`rule_builder_labels` baselines, and selects the minimum-override prior
  match in `_match_prior_workflow_baseline` in `src/code_mower/upgrade.py` so
  unmodified `v1.6.1`, `v1.6.2`, `v1.8.0`, `v1.11.0`, and `v1.11.1`
  repositories upgrade cleanly with zero spurious `preserved_overrides`.

## Upgrade

Users already on `v1.11.1`, `v1.11.0`, `v1.10.0`, or `v1.9.0` installed in a
PyPI-managed `uv tool`, `pipx`, or dedicated `pip` virtual environment can
upgrade directly after publication via `code-mower self-update` (which also
upgrades a detected local `audit-runner-venv` alongside the CLI unless
`--skip-runner-venv` is passed):

```bash
code-mower self-update --version 1.11.2
hash -r
code-mower --version
```

Users upgrading from `v1.8.0` or earlier (which predate `self-update`) should
upgrade one stable tool environment to `v1.11.2` after publication using the
exact pinned reinstall command for the installer that owns `code-mower`
(matching [Upgrade An Existing Repository](upgrade-existing-repo.md)):

- **uv tool:** `uv tool install --python 3.12 --reinstall --refresh-package code-mower code-mower==1.11.2`
- **pipx:** `PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==1.11.2` (with `export CODE_MOWER_PYTHON="$(command -v python3.12)"`)
- **pip (dedicated venv):** `"/path/to/code-mower-venv/bin/python" -m pip install --no-cache-dir --upgrade code-mower==1.11.2` (invoking the owning virtual environment's `bin/python` rather than ambient `python3.12`)

Confirm `hash -r`, `command -v code-mower` still identifies that installer, and
`code-mower --version` prints `code-mower 1.11.2` before refreshing repository
setup with `code-mower upgrade`:

```bash
code-mower upgrade --pin v1.11.2 --dry-run
code-mower doctor --adoption --repo OWNER/REPO --concise
```

Review `code-mower upgrade --pin v1.11.2 --dry-run` and retain `--pin v1.11.2`
when applying (`code-mower upgrade --pin v1.11.2`) so repositories pinned to
`v1.11.1` or earlier advance to `v1.11.2` (refreshing
`code-mower-agent-pr-labeler.yml`, `local-audit-request.yml`,
`*-clear-stale.yml`, `local-cli-audit.yml`, `tools/clear_stale.py`, and
`tools/audit_publication.py` with zero spurious overrides on unmodified
`v1.6.1`/`v1.6.2`/`v1.8.0`/`v1.11.0`/`v1.11.1` workflows while preserving
repository-specific permissions, App-token bindings, wrappers, and docs).
Repositories without `code-mower.yml` that manage only a standalone pin file
and `.code-mower/AGENT_RULES.md` can run
`code-mower upgrade --pin v1.11.2 --pin-only --dry-run` (and apply without
`--dry-run`). Multi-repo self-hosted runner fleets can be inspected or upgraded
with `code-mower runners status` and `code-mower runners upgrade`. Auto-merge
remains off until the repository owner adds the configured label to a PR.
Optional extras (`[acp]`, `[github-app]`, `[coworker]`) remain opt-in and
outside the base dependency set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.11.1 upgrade and disposable rollback, `code-mower
self-update` and automatic runner-venv upgrade from `v1.11.1` to `v1.11.2`,
single-owner `agent-pr-labeler` / `clear-stale` separation, existing
`builder:*` label fallback matching honoring `merge_authority_excludes_author`
on non-prefixed branches, `[synchronize, reopened]` `clear-stale` cleanup,
job-level per-lane `local-audit-request` concurrency and `requested_lane`
dispatch scoping, event-snapshot-aware `clear_stale` fallback dispatch and
`--dispatch-workflow` deduplication, zero-override
`v1.6.1`/`v1.6.2`/`v1.8.0`/`v1.11.0`/`v1.11.1` workflow upgrades,
release-event `resolve-run` binding, independent exact-head review,
publication without rebuilding, and canonical reinstall. See the
[v1.11.2 qualification contract](v1112-qualification.md).
