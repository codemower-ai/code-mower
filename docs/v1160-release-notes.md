# Code Mower v1.16.0 Release Notes

v1.16.0 is a minor release on top of v1.15.0
(`cb9fcca2a46fb0bfbd955da4e340dd5e70bce7cb`) delivering core 2-stage branch
protection bootstrap and fleet visibility (`branch_protection:` schema in
`config.py`, `code-mower doctor --fix-branch-protection --branch-protection-stage auto|ci|gate --dry-run`
in `doctor_checks/github_branch.py`, and `fleet.repo.<repo>.branch_protection`
in `doctor_fleet.py` in #1326 at `e1126267`, Closes #1322), gate and P2
hardening (`audit_labeler_lib.py`, `p2_gate_bridge.py`, and
`templates/workflows/code-mower-gate.yml.j2` for source-run base-change cutoff,
replacement audit control-comment preservation, live base force-push P2
check-in scopes, and keeping gate shell steps under actionlint/shellcheck's
64KB pipe limit in #1328 at `1443996f`, Closes #1321), Hosted Cloud Gate shadow
parity fixes and bounded async webhook dispatch (`github_app/dispatcher.py`,
`github_app/reconciler.py`, `github_app/policy_parity.py`, and
`github_app/cli.py` returning `HTTP 202` with structured NDJSON logging in
#1327 at `6ea7bf22`), Fleet and CLI DX improvements (`code-mower runners add`
sibling env sync, non-interactive SSH `PATH` fallback, `pipx_metadata.json`
`self-update` backend preservation, and `doctor --fleet` fail-closed JS
release-facts parsing and bounded orphan-branch scans in #1325 at `a94a158a`),
and updated published-baseline roadmap documentation (#1324 at `e02e8c82`). It
preserves the existing v1.15.0 single-owner workflow separation, thin reusable
callers, delta fix-round audit, companion-bot scaffolder, GraphQL
`timelineItems` override, calibration suite, opt-in `ubuntu-latest` cloud audit
lane, privacy, Slack, Board, Graphify, runner-management, and hosted-service
boundaries.

## What changed

- **Core 2-stage branch protection bootstrap and fleet visibility (#1326 at `e1126267`, Closes #1322, Ref #1323).**
  - Adds optional `branch_protection:` schema and strict validation in
    `code-mower.yml` (`enabled`, `strict`, `require_pr`, `required_approvals`,
    `required_checks`, `require_gate`) in `src/code_mower/config.py`.
  - Extends `code-mower doctor --fix-branch-protection` in
    `src/code_mower/doctor_checks/github_branch.py` and `src/code_mower/doctor.py`
    with `--branch-protection-stage auto|ci|gate` and `--dry-run`:
    - Stage 1 (`ci`): on HTTP 404 (never on 403/5xx or ruleset-protected
      branches), PUTs non-deadlocking branch protection with verified
      auto-discovered CI checks (from >=2 merged PRs + unconditional
      default-branch workflow jobs, preserving CI `app_id` bindings and
      excluding Code Mower internal jobs) or explicit configured
      `required_checks`.
    - Stage 2 (`auto` or `gate`): when adding `code-mower/gate` to
      `required_status_checks`, `auto` first verifies that `code-mower/gate`
      has passed on the newest PR head with no conflicting or truncated gate
      writers (whereas explicit `gate` adds `code-mower/gate` immediately
      without that passing-PR probe); when `code-mower/gate` is already
      required with a mismatched or `app_id=15368` publisher binding, either
      stage rebinds it directly to the requested target (`-1` Any source unless
      `--gate-app-id` is supplied). Both paths non-destructively PATCH
      `required_status_checks`, refresh classic protection, and reject
      conflicting active repository rulesets before mutation.
  - Adds `fleet.repo.<repo>.branch_protection` visibility to
    `code-mower doctor --fleet` across classic protection and repository
    rulesets for unprotected branches, force-push-enabled branches, and
    `app_id=15368` deadlocks.
- **Gate and P2 edge-case hardening (#1328 at `1443996f`, Closes #1321, Ref #1323).**
  - Hardens source-run base-change cutoff, replacement audit control-comment
    preservation (re-arming control comments), and live base force-push P2
    check-in scopes across `src/code_mower/audit_labeler_lib.py`,
    `tools/audit_labeler_lib.py`, `src/code_mower/p2_gate_bridge.py`,
    `src/code_mower/templates/workflows/code-mower-gate.yml.j2`,
    `src/code_mower/templates/upgrade_workflow_baselines.json`,
    `.github/workflows/code-mower-gate.yml`, and
    `.github/workflows/code-mower-gate-reusable.yml`.
  - Keeps the gate workflow shell step cleanly under actionlint/shellcheck's
    64KB pipe limit.
- **Hosted Cloud Gate parity and bounded async webhook ack (#1327 at `6ea7bf22`, Ref #1323).**
  - Fixes Hosted Cloud Gate shadow parity blockers in
    `src/code_mower/github_app/reconciler.py`,
    `src/code_mower/github_app/policy_parity.py`, and
    `src/code_mower/github_app/auth.py` (thin reusable caller regex matching,
    `pull_request_target` empty `pull_requests: []` verification, and personal
    solo-owner parity).
  - Decouples webhook reconciliation into a bounded async queue (`HTTP 202`
    immediate acknowledgement) with structured NDJSON logging in
    `src/code_mower/github_app/dispatcher.py` and
    `src/code_mower/github_app/cli.py`.
- **Fleet and CLI DX improvements (#1325 at `a94a158a`, Ref #1323).**
  - `code-mower runners add` (`src/code_mower/runners.py`): syncs shared
    runner env keys (`PATH`, `CODEX_AUDIT_VENV_PATH`, `CLAUDE_AUDIT_MAX_*`,
    `LANE_*_EXTRA_FLAGS`) from a healthy sibling runner without copying
    per-runner secrets/IDs or clobbering explicit overrides, with POSIX
    symlink-hop validation, macOS Homebrew `gid=80` support, and
    case-insensitive/samefile runner-root exclusion.
  - Non-interactive SSH (`src/code_mower/runners.py`): auto-resolves
    `~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`, and
    `~/.local/bin/code-mower` fallback without remote `~/.bashrc` edits.
  - `code-mower self-update` (`src/code_mower/self_update.py`): accepts benign
    `pipx_metadata.json` metadata (`pip_args`/`venv_args`, `--without-pip`,
    whitespace around exact `==` PyPI specs) and preserves recorded `pipx`
    `--backend` (`pip`/`uv`) while keeping all safety guards intact.
  - `code-mower doctor --fleet` (`src/code_mower/doctor_fleet.py`): recognizes
    `src/lib/release-facts.generated.js` via a strict fail-closed line parser
    (eliminating false missing-file warnings and validating client version,
    release tag, and package spec) and bounds closed-PR orphan branch scans
    with early exit and clearer truncation reporting.
- **Published v1.15.0 baseline and v1.16.0 roadmap sync (#1324 at `e02e8c82`).**
  - Records the published `v1.15.0` baseline and `v1.16.0` Epic `#1323` scope
    in `docs/current-state-and-roadmap.md`.

## Upgrade

Users already on `v1.15.0`, `v1.14.0`, `v1.12.0`, `v1.11.x`, `v1.10.0`, or
`v1.9.0` installed in a PyPI-managed `uv tool`, `pipx`, or dedicated `pip`
virtual environment can upgrade directly after publication via
`code-mower self-update`, then sync local AI client rules (users already on
`v1.15.0+` can chain `--sync-rules` and `--runners-host <host>` in one command):

```bash
code-mower self-update --version 1.16.0
hash -r
code-mower --version
code-mower agent sync-rules
```

Users upgrading from `v1.8.0` or earlier — as well as `v1.9.0`–`v1.15.0` `pipx`
installs where the older `code-mower self-update` refuses benign
`pipx_metadata.json` (`--without-pip`, `pip_args`/`venv_args`, or `uv`
backends, fixed in `v1.16.0` by `#1325`) — should upgrade one stable tool
environment to `v1.16.0` after publication using the exact pinned reinstall
command for the installer that owns `code-mower` (matching
[Upgrade An Existing Repository](upgrade-existing-repo.md); pass
`--backend uv` to `pipx install` if your existing `pipx` venv uses the `uv`
backend — future upgrades from `v1.16.0+` preserve the backend automatically):

- **uv tool:** `uv tool install --python 3.12 --reinstall --refresh-package code-mower code-mower==1.16.0`
- **pipx:** `PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==1.16.0`
- **pip (dedicated venv):** `"/path/to/code-mower-venv/bin/python" -m pip install --no-cache-dir --upgrade code-mower==1.16.0`

Confirm `hash -r` and `code-mower --version` prints `code-mower 1.16.0`, then
preview repository refreshes with
`code-mower upgrade --to-thin-reusable --reusable-ref v1.16.0` (dry-run by
default; pass `--apply` after reviewing the plan) or
`code-mower upgrade --pin v1.16.0 --dry-run` (then `--apply`) for
copied-workflow repos, preview 2-stage branch protection with
`code-mower doctor --fix-branch-protection --branch-protection-stage auto --dry-run`,
and audit fleet consistency with `code-mower doctor --fleet`. Optional extras
(`[acp]`, `[github-app]`, `[coworker]`) remain opt-in and outside the base
dependency set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.15.0 upgrade and disposable rollback, 2-stage branch
protection bootstrap and fleet visibility (#1326, Closes #1322), gate and P2
hardening (#1328, Closes #1321), Hosted Cloud Gate parity and async webhook
dispatch (#1327), Fleet and CLI DX improvements (#1325), release-event
`resolve-run` binding, independent exact-head review, publication without
rebuilding, and canonical reinstall. See the
[v1.16.0 qualification contract](v1160-qualification.md).
