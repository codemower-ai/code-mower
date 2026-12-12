# Code Mower v1.10.0 Release Notes

v1.10.0 delivers the fast onboarding, flexible audit severity policy,
companion-bot integration, pin-only upgrade, and CI performance milestone on
top of v1.9.0: 1-file `thin` reusable workflow onboarding (`code-mower init
--profile thin`, `docs/thin-onboarding.md`), configurable
`audit.blocker_severities` with a mandatory `P0`/`P1` floor, official Devin
Bot and Grok Bot companion templates (`integrations/`), `code-mower upgrade
--pin-only` for pin-only repositories without `code-mower.yml`, and ~20x
faster upgrade and actionlint YAML parsing via PyYAML's C-backed `CSafeLoader`
/ `CBaseLoader`. It preserves the existing v1.9 privacy, Slack, Board,
Graphify, runner-management, and hosted-service boundaries.

## What changed

- **1-file `thin` reusable workflow profile and `<3`-minute onboarding (#1236, #1246).**
  Adds `code-mower init --profile thin` (`templates/workflows/code-mower-thin.yml.j2`,
  `docs/thin-onboarding.md`) emitting only `.github/workflows/code-mower.yml`
  (invoking pinned `codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@<pin>`
  with zero `tools/*.py` mirrors), minimal `code-mower.yml` (preserving
  existing profiles, lanes, budgets, and authorities in-place when adding
  `profiles.thin`), and `.code-mower/AGENT_RULES.md`. Also adds `code-mower
  upgrade --pin` support for thin repos, `.yml`/`.yaml` gate-workflow
  coexistence and policy-profile parity guards, custom App secret and reviewer
  input preservation, thin-aware `lane_status` rerun commands targeting
  `code-mower.yml`, and `doctor --adoption --profile thin`.
- **Configurable `audit.blocker_severities` policy with mandatory `P0`/`P1` floor (#1238, #1245).**
  Adds `audit.blocker_severities` in trusted default-branch `code-mower.yml`
  (`config.py`, `codex_audit_pr.py`, `claude_audit_pr.py`, `preflight.py`,
  `delta_audit.py`, `policy_profiles.py`) so repositories can configure whether
  `P2` findings block merge or remain advisory while always enforcing `P0` and
  `P1` as a non-negotiable mandatory floor (rejecting `P3` as a blocker,
  escalating critical paths under advisory `P2`, honoring `blocker_severities`
  in `preflight`, and failing closed on unreadable trusted blocker policy).
- **Official Devin Bot and Grok Bot companion templates (#1237, #1243).**
  Adds turnkey companion templates under `integrations/devin-bot/` (`README.md`,
  `playbook.md`, `bot-trigger.example.json`) and `integrations/grok-bot/`
  (`README.md`, `instructions.md`, `bot-trigger.example.json`) with contract
  tests (`tests/test_companion_bots.py`), preserving strict separation of
  duties (external Claude + Codex auditors and `code-mower/gate` merge
  authority), head-SHA-bound blocked-audit wakeups via `code-mower
  audit-findings --repo ... --pr ... --sha ... --json`, and post-commit
  preflight ordering before push.
- **Pin-only repository upgrades (`code-mower upgrade --pin-only`) (#1232, #1239).**
  Adds `code-mower upgrade --pin <tag-or-sha> --pin-only` (with optional
  `--force`, `--config`, `--builders`, `--dry-run`, `--check`, `--json`) in
  `upgrade.py` for repositories without `code-mower.yml`: deterministically
  updates `tools/code_mower_standalone_pin.env` (when present, enforcing
  strict single-line POSIX shell validation and LF canonicalization while
  failing closed on unsupported syntax) and `.code-mower/AGENT_RULES.md`
  (preserving local customizations unless `--force` is passed), keeps custom
  `.github/workflows/*.yml|*.yaml` strictly read-only, and emits advisory
  `manual_review` hints for outdated literal `code-mower==<version>` pins.
- **~20x faster upgrade and workflow actionlint YAML parsing (#1235, #1244).**
  Switches workflow YAML parsing in `upgrade.py`, `workflow_actionlint.py`,
  and `tools/workflow_actionlint.py` to PyYAML's C-backed `CSafeLoader` /
  `CBaseLoader` (with safe fallback when libyaml is unavailable), bounded LRU
  caching, and identical-workflow short-circuiting, cutting
  `tests/test_upgrade.py` runtime from ~214s to ~11s (~19.9x speedup) with
  zero weakened assertions.

## Upgrade

Users already on `v1.9.0` installed in a PyPI-managed `uv tool`, `pipx`, or
dedicated `pip` virtual environment can upgrade directly after publication via
`code-mower self-update` (which also upgrades a detected local
`audit-runner-venv` alongside the CLI unless `--skip-runner-venv` is passed):

```bash
code-mower self-update --version 1.10.0
hash -r
code-mower --version
```

Users upgrading from `v1.8.0` or earlier (which predate `self-update`) should
upgrade one stable tool environment to `v1.10.0` after publication using the
exact pinned reinstall command for the installer that owns `code-mower`
(matching [Upgrade An Existing Repository](upgrade-existing-repo.md)):

- **uv tool:** `uv tool install --python 3.12 --reinstall --refresh-package code-mower code-mower==1.10.0`
- **pipx:** `PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==1.10.0` (with `export CODE_MOWER_PYTHON="$(command -v python3.12)"`)
- **pip (dedicated venv):** `"/path/to/code-mower-venv/bin/python" -m pip install --no-cache-dir --upgrade code-mower==1.10.0` (invoking the owning virtual environment's `bin/python` rather than ambient `python3.12`)

Confirm `hash -r`, `command -v code-mower` still identifies that installer, and
`code-mower --version` prints `code-mower 1.10.0` before refreshing repository
setup with `code-mower upgrade`:

```bash
code-mower upgrade --pin v1.10.0 --dry-run
code-mower doctor --adoption --repo OWNER/REPO --concise
```

Review `code-mower upgrade --pin v1.10.0 --dry-run` and retain `--pin v1.10.0`
when applying (`code-mower upgrade --pin v1.10.0`) so repositories pinned to an
earlier release advance to `v1.10.0` while repository-specific permissions,
App-token bindings, wrappers, and docs remain intact. Repositories without
`code-mower.yml` that manage only a standalone pin file and
`.code-mower/AGENT_RULES.md` can run
`code-mower upgrade --pin v1.10.0 --pin-only --dry-run` (and apply without
`--dry-run`). Multi-repo self-hosted runner fleets can be inspected or upgraded
with `code-mower runners status` and `code-mower runners upgrade`. Auto-merge
remains off until the repository owner adds the configured label to a PR.
Optional extras (`[acp]`, `[github-app]`, `[coworker]`) remain opt-in and
outside the base dependency set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.9.0 upgrade and disposable rollback, `code-mower
self-update` and automatic runner-venv upgrade from `v1.9.0` to `v1.10.0`,
1-file `thin` profile onboarding (`code-mower init --profile thin`,
`docs/thin-onboarding.md`), configurable `audit.blocker_severities` with
mandatory `P0`/`P1` floor, Devin Bot and Grok Bot companion templates
(`integrations/`), `code-mower upgrade --pin-only`, `CSafeLoader`/`CBaseLoader`
workflow YAML parsing acceleration, release-event `resolve-run` binding,
independent exact-head review, publication without rebuilding, and canonical
reinstall. See the
[v1.10.0 qualification contract](v110-qualification.md).
