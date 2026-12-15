# Code Mower v1.17.0 Release Notes

v1.17.0 is a minor release on top of v1.16.0
(`26361d9461ab24faf9be61fb5260f3ceeace1646`) delivering Hosted Cloud Gate fleet
hardening and zero-content-read policy projections (`github_app/reconciler.py`
and `github_app/policy_parity.py` in #1330 at `46455fe4` and #1335 at
`ab3b40c8`), reviewer calibration tuning, replay cost extraction, and
anti-ratchet convergence (`codex_audit_pr.py`, `claude_audit_pr.py`,
`templates/lane_prompts/base-audit.md`, `preflight.py`, `delta_audit.py`,
`delta_prompt.py`, `replay.py`, `reviewer_spend.py`, `calibration_benchmark.py`,
and `calibration_suite.py` in #1334 at `5ca5e060`, #1340 at `25d59728`, and
#1337 at `dc6cd36b`), zero-PAT GitHub App labeler fallback and fail-closed
ephemeral runner home isolation (`templates/workflows/code-mower-agent-pr-labeler.yml.j2`,
`upgrade.py`, `provider_runners/process.py`, `antigravity_cli_audit_pr.py`,
`gemini_cli_audit_pr.py`, `claude_audit_pr.py`, and `claude_cli_environment.py`
in #1339 at `6c7c6947`, #1336 at `a1bf0d33`, and #1343 at `e7618e40`),
first-class operator ergonomics (`code-mower policy show`,
`code-mower gate explain`, 1-command SHA-bound `code-mower decide` shortcuts,
and `code-mower fleet init-config` / `fleet upgrade` / `doctor --fleet`
credential readiness and `--fix-orphans` in #1341 at `edfdbe59` and #1338 at
`4df5427f`), an expanded read-first MCP server (`mcp_server.py` in #1342 at
`bb97e555`), and published-baseline roadmap documentation (#1333 at `5d7a76d8`).
It preserves the existing v1.16.0 single-owner workflow separation, thin
reusable callers, 2-stage branch protection bootstrap, gate and P2 hardening,
delta fix-round audits, companion-bot scaffolder, GraphQL `timelineItems`
override, calibration suite, opt-in `ubuntu-latest` cloud audit lane, privacy,
Slack, Board, Graphify, runner-management, and hosted-service boundaries.

## What changed

- **Hosted Cloud Gate housekeeping parity and zero-content-read policy projections (#1330 at `46455fe4`, #1335 at `ab3b40c8`, Ref #1332).**
  - Prioritizes non-passing housekeeping check runs ahead of already-passing
    runs in `src/code_mower/github_app/reconciler.py` so newer passing runs
    cannot starve verification or suppression of older failing or cancelled
    housekeeping runs (#1330).
  - Adds `local-audit-request` housekeeping parity and zero-content-read
    structured repository policy projections
    (`CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON` and
    `export_repo_policy_projection`) across
    `src/code_mower/github_app/policy_parity.py` and
    `src/code_mower/github_app/reconciler.py` (#1335).
- **Zero-PAT GitHub App labeler fallback and ephemeral runner isolation (#1339 at `6c7c6947`, #1336 at `a1bf0d33`, #1343 at `e7618e40`, Ref #1332).**
  - Adds zero-PAT GitHub App installation token fallback and REST
    `issues/{n}/labels` mutations in
    `src/code_mower/templates/workflows/code-mower-agent-pr-labeler.yml.j2`,
    plus YAML AST upgrade handling (`_has_flow_token_binding`) in
    `src/code_mower/upgrade.py` and updated workflow baselines (#1339).
  - Adds fail-closed ephemeral clean `HOME`/`TMPDIR` isolation with allowlisted
    read-only credentials for Antigravity, Gemini, and Claude audit runners
    across `src/code_mower/provider_runners/process.py`,
    `src/code_mower/antigravity_cli_audit_pr.py`,
    `src/code_mower/gemini_cli_audit_pr.py`,
    `src/code_mower/claude_audit_pr.py`, and
    `src/code_mower/claude_cli_environment.py` (#1336).
  - Preserves macOS Keychain `HOME` lookup while isolating `XDG_*`/`TMPDIR` and
    enforcing `CLAUDE_CODE_SAFE_MODE=1` for Claude audit runners in
    `src/code_mower/claude_cli_environment.py` (#1343).
- **Reviewer calibration tuning, Round-2 anti-ratchet nudges, and real replay cost extraction (#1334 at `5ca5e060`, #1340 at `25d59728`, #1337 at `dc6cd36b`, Ref #1332).**
  - Tunes Codex P2-vs-P3 severity calibration and Claude recall-floor review
    rubrics while preserving trusted decision exceptions in
    `src/code_mower/codex_audit_pr.py`, `src/code_mower/claude_audit_pr.py`,
    and `src/code_mower/templates/lane_prompts/base-audit.md` (#1334).
  - Adds Round-2 ratchet-churn detection and simplification nudges in
    `src/code_mower/preflight.py`, `src/code_mower/delta_audit.py`, and
    `src/code_mower/delta_prompt.py` (#1340).
  - Scopes diff-only `INSUFFICIENT_CONTEXT:` prompts to Antigravity in
    replay/seeded benchmarks and extracts real `reviewer_usd` and token usage
    into 4-bucket cost summaries across `src/code_mower/replay.py`,
    `src/code_mower/reviewer_spend.py`,
    `src/code_mower/calibration_benchmark.py`, and
    `src/code_mower/calibration_suite.py` (#1337).
- **6 Control Knobs, compact PR Verdict Receipt, and 1-command SHA-bound decisions (#1341 at `edfdbe59`, Ref #1332).**
  - Adds `code-mower policy show` (`src/code_mower/policy_profiles.py`) to
    inspect the 6 effective control knobs from `code-mower.yml`.
  - Adds `code-mower gate explain` to print a compact 4–5 line PR Verdict
    Receipt with a 1-step unblock command.
  - Adds 1-command SHA-bound owner shortcuts
    (`code-mower decide --pr <N> --approve-protected-path` and
    `code-mower decide --pr <N> --waive <finding_id> --post`, or with explicit
    `--head-sha <sha>` for offline rendering) in `src/code_mower/decisions.py`
    and `src/code_mower/cli.py`.
- **Read-first MCP server expansion (#1342 at `bb97e555`, Ref #1332).**
  - Expands the read-only MCP server in `src/code_mower/mcp_server.py` with
    `audit_verdict_get`, `gate`, `calibration_report`, and `doctor` tools while
    keeping `decide` and state-mutating operations strictly excluded (`-32601`).
- **Fleet credential readiness, `--fix-orphans`, `fleet init-config`, and `fleet upgrade` (#1338 at `4df5427f`, Ref #1332).**
  - Extends `code-mower doctor --fleet` with credential readiness checks and
    the `--fix-orphans` alias in `src/code_mower/doctor_fleet.py`.
  - Adds `code-mower fleet init-config` (writing
    `~/.config/code-mower/fleet.json` with `0600` permissions for zero-flag
    fleet commands) and `code-mower fleet upgrade` (dry-run by default; pass
    `--apply --builder <vendor>` to open upgrade PRs for thin-caller workflow
    pins across fleet repositories with builder provenance) in
    `src/code_mower/doctor_fleet.py` and `src/code_mower/cli.py`.
- **Published v1.16.0 baseline and v1.17.0 roadmap sync (#1333 at `5d7a76d8`).**
  - Records the published `v1.16.0` baseline and `v1.17.0` Epic `#1332` scope
    in `docs/current-state-and-roadmap.md`.

## Upgrade

Users already on `v1.16.0`, `v1.15.0`, `v1.14.0`, `v1.12.0`, `v1.11.x`,
`v1.10.0`, or `v1.9.0` installed in a PyPI-managed `uv tool`, `pipx`, or
dedicated `pip` virtual environment can upgrade directly after publication via
`code-mower self-update`, then sync local AI client rules (users already on
`v1.15.0+` can chain `--sync-rules` and `--runners-host <host>` in one command):

```bash
code-mower self-update --version 1.17.0
hash -r
code-mower --version
code-mower agent sync-rules
```

Users upgrading from `v1.8.0` or earlier — as well as `v1.9.0`–`v1.15.0` `pipx`
installs where an older `code-mower self-update` refuses benign
`pipx_metadata.json` (`--without-pip`, `pip_args`/`venv_args`, or `uv`
backends, fixed in `v1.16.0+`) — should upgrade one stable tool environment to
`v1.17.0` after publication using the exact pinned reinstall command for the
installer that owns `code-mower` (matching
[Upgrade An Existing Repository](upgrade-existing-repo.md); pass
`--backend uv` to `pipx install` if your existing `pipx` venv uses the `uv`
backend):

- **uv tool:** `uv tool install --python 3.12 --reinstall --refresh-package code-mower code-mower==1.17.0`
- **pipx:** `PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==1.17.0`
- **pip (dedicated venv):** `"/path/to/code-mower-venv/bin/python" -m pip install --no-cache-dir --upgrade code-mower==1.17.0`

Confirm `hash -r` and `code-mower --version` prints `code-mower 1.17.0`, then
preview repository refreshes with
`code-mower upgrade --to-thin-reusable --reusable-ref v1.17.0` (dry-run by
default; pass `--apply` after reviewing the plan) or
`code-mower fleet upgrade --target-ref v1.17.0` across a configured fleet
inventory, inspect effective policy with `code-mower policy show`, and audit
fleet consistency with `code-mower doctor --fleet`. Optional extras
(`acp`, `github-app`, `coworker`) remain opt-in and outside the base
dependency set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.16.0 upgrade and disposable rollback, Hosted Cloud Gate
housekeeping parity and zero-content-read policy projections (#1330, #1335),
zero-PAT GitHub App labeler fallback and ephemeral runner isolation (#1339,
#1336, #1343), reviewer calibration tuning, Round-2 anti-ratchet nudges, and
replay cost extraction (#1334, #1340, #1337), operator CLI shortcuts (#1341),
read-first MCP server expansion (#1342), fleet DX automation (#1338),
release-event `resolve-run` binding, independent exact-head review, publication
without rebuilding, and canonical reinstall. See the
[v1.17.0 qualification contract](v1170-qualification.md).
