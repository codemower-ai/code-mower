# Code Mower v1.11.1 Release Notes

v1.11.1 is a targeted patch release on top of v1.11.0
(`0479664bfeb8526afa33a5683e57b9a733fd396b`) hardening standalone P2 round-limit
graduation, GitHub App actor resolution, policy-aware P2 cap configuration,
anti-gaming progress evaluation, and upgrade permissions (#1252, #1265 at
`dc1a8688`). It preserves the existing v1.11.0 delta fix-round audit,
companion-bot scaffolder, GraphQL `timelineItems` override, privacy, Slack,
Board, Graphify, runner-management, thin-profile, and hosted-service
boundaries.

## What changed

- **Verified standalone `tools/` bundle and GitHub App installation-token actor resolution (#1252, #1265).**
  Verifies that the real `apply_init_plan` standalone `tools/` support bundle
  (`tools/decisions.py`, `tools/audit_labeler_lib.py`, and
  `tools/p2_gate_bridge.py`) imports cleanly under isolated `python -I` with
  zero stubs and zero `src/` on `PYTHONPATH`, exports
  `CODE_MOWER_GATE_APP_SLUG` from the `actions/create-github-app-token` step
  output (`app-slug`) across `code-mower-gate.yml.j2`,
  `.github/workflows/code-mower-gate.yml`, and
  `.github/workflows/code-mower-gate-reusable.yml` (allowlisted in
  `agent_rules.py`), and updates
  `p2_gate_bridge._resolve_posting_actor_login` to resolve `<app-slug>[bot]`
  directly when an installation token is active instead of invoking a failing
  GraphQL `viewer` query (retaining the GraphQL fallback only when `app_slug`
  is absent).
- **Effective blocker-policy P2 cap auto-disable and clean upgrade toggling (#1252, #1265).**
  Adds `effective_blocker_severities_from_config` in `src/code_mower/config.py`
  (plus a standalone `tools/` fallback in `src/code_mower/p2_gate_bridge.py`)
  combining `audit.blocker_severities` with explicit `audit.policy_profile`,
  and updates `src/code_mower/init.py` and `src/code_mower/upgrade.py` so
  repositories whose effective blocker policy omits `P2` automatically disable
  `p2_round_limit` in generated `CODE_MOWER_P2_CAP_JSON`, omit default
  `checks: read`, and skip P2 CI `workflow_run` triggers /
  `CODE_MOWER_GATE_CHECKS_TOKEN` (while keeping P2 cap active when an explicit
  profile such as `team` retains `P2`, cleanly toggling default `checks: read`
  and baselines across disable/re-enable upgrades and thin conversions, and
  preserving genuine custom permissions or explicit workflow overrides).
- **Hardened P2 CI verification, truncated `PASS` guards, relocated-ID anti-gaming, and upgrade executable bits (#1252, #1265).**
  Shares canonical auxiliary non-CI Code Mower workflow exclusions across
  `_discover_pr_ci_workflows` and `_gh_check_ci_passed` (including
  `builder-provenance.yml`, `code-mower-standalone-shadow.yml`,
  `private-standalone-shadow.yml`, and labeler/bridge workflows), requires at
  least one non-skipped `conclusion == "success"` `github-actions` check run
  inside each required CI workflow's `check_suite_id` (blocking all-skipped
  draft PR runs from counting as green), fails closed in
  `_parse_audit_comment_findings` when truncated or metadata-only `PASS`
  comments omit complete findings, hardens `src/code_mower/p2_cap.py` to block
  false `round_reduction` credit for findings relocated from touched paths to
  untouched paths (matching by exact `finding_id` or normalized title via a
  filename-order-independent per-lane withheld relocation pool so later fixes
  still earn progress), prepends the `v1.11.0` baseline in
  `src/code_mower/templates/upgrade_workflow_baselines.json`, and marks
  `tools/lanes/lineage-producer.sh` with mode `0755` so `init`/`upgrade`
  preserves executable bits (with minor follow-up edge cases tracked in
  #1268).

## Upgrade

Users already on `v1.11.0`, `v1.10.0`, or `v1.9.0` installed in a PyPI-managed
`uv tool`, `pipx`, or dedicated `pip` virtual environment can upgrade directly
after publication via `code-mower self-update` (which also upgrades a detected
local `audit-runner-venv` alongside the CLI unless `--skip-runner-venv` is
passed):

```bash
code-mower self-update --version 1.11.1
hash -r
code-mower --version
```

Users upgrading from `v1.8.0` or earlier (which predate `self-update`) should
upgrade one stable tool environment to `v1.11.1` after publication using the
exact pinned reinstall command for the installer that owns `code-mower`
(matching [Upgrade An Existing Repository](upgrade-existing-repo.md)):

- **uv tool:** `uv tool install --python 3.12 --reinstall --refresh-package code-mower code-mower==1.11.1`
- **pipx:** `PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==1.11.1` (with `export CODE_MOWER_PYTHON="$(command -v python3.12)"`)
- **pip (dedicated venv):** `"/path/to/code-mower-venv/bin/python" -m pip install --no-cache-dir --upgrade code-mower==1.11.1` (invoking the owning virtual environment's `bin/python` rather than ambient `python3.12`)

Confirm `hash -r`, `command -v code-mower` still identifies that installer, and
`code-mower --version` prints `code-mower 1.11.1` before refreshing repository
setup with `code-mower upgrade`:

```bash
code-mower upgrade --pin v1.11.1 --dry-run
code-mower doctor --adoption --repo OWNER/REPO --concise
```

Review `code-mower upgrade --pin v1.11.1 --dry-run` and retain `--pin v1.11.1`
when applying (`code-mower upgrade --pin v1.11.1`) so repositories pinned to
`v1.11.0` or earlier advance to `v1.11.1` (refreshing standalone
`tools/p2_gate_bridge.py`, `tools/p2_cap.py`, `CODE_MOWER_GATE_APP_SLUG` gate
wiring, and policy-aware `CODE_MOWER_P2_CAP_JSON` generation while preserving
executable bits on managed shell helpers, repository-specific permissions,
App-token bindings, wrappers, and docs). Repositories without `code-mower.yml`
that manage only a standalone pin file and `.code-mower/AGENT_RULES.md` can run
`code-mower upgrade --pin v1.11.1 --pin-only --dry-run` (and apply without
`--dry-run`). Multi-repo self-hosted runner fleets can be inspected or upgraded
with `code-mower runners status` and `code-mower runners upgrade`. Auto-merge
remains off until the repository owner adds the configured label to a PR.
Optional extras (`[acp]`, `[github-app]`, `[coworker]`) remain opt-in and
outside the base dependency set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.11.0 upgrade and disposable rollback, `code-mower
self-update` and automatic runner-venv upgrade from `v1.11.0` to `v1.11.1`,
standalone `tools/` bundle isolated execution (`decisions.py`,
`audit_labeler_lib.py`, `p2_gate_bridge.py`), `CODE_MOWER_GATE_APP_SLUG`
installation-token actor resolution, effective blocker-policy
`CODE_MOWER_P2_CAP_JSON` auto-disable and upgrade toggling, hardened
`_gh_check_ci_passed` and truncated `PASS` finding guards, relocated-ID and
title-fallback anti-gaming protection in `p2_cap.py`, executable bit
preservation during `code-mower upgrade`, release-event `resolve-run` binding,
independent exact-head review, publication without rebuilding, and canonical
reinstall. See the [v1.11.1 qualification contract](v1111-qualification.md).
