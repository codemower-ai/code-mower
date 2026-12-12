# Code Mower v1.9.0 Release Notes

v1.9.0 delivers the zero-friction upgrade, multi-agent onboarding, self-hosted
runner management, private-repo finding visibility, and adoption-hardening
milestone on top of v1.8.0: `code-mower self-update` with automatic local
`audit-runner-venv` upgrade, `code-mower agent setup` and `agent status` with
auto-detected builder identity in `preflight`, `code-mower runners` (`status`,
`upgrade`, `add`) for multi-repo self-hosted audit runner fleets, opted-in
sanitized PR findings on private repositories with temp-worktree path
normalization and `code-mower audit-findings`, `clear_stale` author-exclusion
enforcement with blank-line `Co-Authored-By:` trailer resilience and
single-pass exhaustive `preflight`, and GitHub-App-aware `doctor --adoption`
with `--fix-branch-protection` and owner-login-in-`*_BOT_AUTHORS` guardrails.
It preserves the existing v1.8 privacy, Slack, Board, Graphify, and
hosted-service boundaries.

## What changed

- **Zero-friction `code-mower self-update` and automatic runner-venv upgrade (#1220, #1221, #1223, #1240).**
  Adds `code-mower self-update` (`self_update.py`) to detect the active
  installer (`uv`, `pipx`, or `pip`), refuse unmanaged or non-PyPI direct-URL
  tool environments cleanly, upgrade safely with no-downgrade protection by
  default, and automatically upgrade a detected local self-hosted
  `audit-runner-venv` alongside the CLI (with `--skip-runner-venv` opt-out and
  `--check` / `--json` support).
- **Multi-agent onboarding (`code-mower agent setup` / `agent status`) and `preflight` builder auto-detect (#1220, #1222).**
  Adds `code-mower agent setup` and `code-mower agent status`
  (`agent_setup.py`) to inspect and wire local AI coding agents (Codex, Claude
  Code, Antigravity, Cursor, and custom hosts) against repository rules and
  provenance conventions, and enables `code-mower preflight` to auto-detect the
  active builder identity when `--builder` is omitted.
- **Self-hosted runner fleet management (`code-mower runners`) (#1223, #1240).**
  Adds `code-mower runners status`, `code-mower runners upgrade`, and
  `code-mower runners add` (`runners.py`) supporting local and validated SSH
  `--host` fleets: discovers macOS LaunchAgents, Linux systemd units, and
  `--runners-dir` configurations, probes per-runner `CODE_MOWER_PYTHON` virtual
  environments, flags missing required service environment variables and macOS
  `SessionCreate=true`, mints short-lived registration tokens strictly via
  `ACTIONS_RUNNER_INPUT_TOKEN` without printing or logging secrets, and
  verifies online status and labels via the GitHub API.
- **Opted-in sanitized findings on private repos, temp-worktree path normalization, and `code-mower audit-findings` (#1225, #1226, #1227).**
  Allows private repositories to opt in to sanitized PR-level finding summaries
  without leaking raw source snippets or local checkout paths, normalizes
  temporary worktree paths in published audit findings, and adds
  `code-mower audit-findings` (`audit_findings.py`) to inspect exact blocking
  findings for a pull request directly from the CLI.
- **`clear_stale` author exclusion, blank-line trailer resilience, and single-pass exhaustive `preflight` (#1228, #1229, #1231, #1233).**
  Enforces author exclusion in `clear_stale` so builder-authored commits cannot
  bypass stale-review cleanup, preserves `CODE_MOWER_BUILDER:<vendor>`
  detection when agents such as Devin insert a blank line before
  `Co-Authored-By:` trailers, and upgrades `code-mower preflight` to surface
  all blocking findings in a single exhaustive pass.
- **GitHub-App-aware `doctor --adoption`, `--fix-branch-protection`, and bot-author guardrails (#1224, #1230, #1234).**
  Hard-fails when branch protection locks required Commit statuses to
  `app_id=15368` (GitHub Actions) instead of allowing the GitHub App check
  source, adds `doctor --adoption --fix-branch-protection` to remediate the
  deadlock safely, flags human owner logins mistakenly added to
  `*_BOT_AUTHORS`, and suppresses unrequired `DISPATCH_TOKEN` nags when the
  GitHub App handles dispatch.

## Upgrade

Because `v1.8.0` does not yet include the `self-update` subcommand, upgrade one
stable tool environment to `v1.9.0` after publication using the exact pinned
reinstall command for the installer that owns `code-mower` (matching
[Upgrade An Existing Repository](upgrade-existing-repo.md)):

- **uv tool:** `uv tool install --python 3.12 --reinstall --refresh-package code-mower code-mower==1.9.0`
- **pipx:** `PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==1.9.0` (with `export CODE_MOWER_PYTHON="$(command -v python3.12)"`)
- **pip (dedicated venv):** `"/path/to/code-mower-venv/bin/python" -m pip install --no-cache-dir --upgrade code-mower==1.9.0` (invoking the owning virtual environment's `bin/python` rather than ambient `python3.12`)

Confirm `hash -r`, `command -v code-mower` still identifies that installer, and
`code-mower --version` prints `code-mower 1.9.0` before refreshing repository
setup with `code-mower upgrade`:

```bash
uv tool install --python 3.12 --reinstall --refresh-package code-mower \
  code-mower==1.9.0
hash -r
command -v code-mower
code-mower --version
code-mower upgrade --pin v1.9.0 --dry-run
code-mower doctor --adoption --repo OWNER/REPO --concise
```

Review `code-mower upgrade --pin v1.9.0 --dry-run` and retain `--pin v1.9.0`
when applying (`code-mower upgrade --pin v1.9.0`) so repositories pinned to an
earlier release advance to `v1.9.0` while repository-specific permissions,
App-token bindings, wrappers, and docs remain intact.

Once `v1.9.0` is installed locally, future releases from `v1.9.0` onward can be
applied with `code-mower self-update` (which also updates a detected local
`audit-runner-venv` alongside the CLI unless `--skip-runner-venv` is passed),
and multi-repo runner fleets can be inspected or upgraded with
`code-mower runners status` and `code-mower runners upgrade`. Auto-merge
remains off until the repository owner adds the configured label to a PR.
Optional extras (`[acp]`, `[github-app]`, `[coworker]`) remain opt-in and
outside the base dependency set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.8.0 upgrade and disposable rollback, `code-mower
self-update` and automatic runner-venv upgrade, `code-mower agent setup` /
`agent status` and `preflight` builder auto-detect, `code-mower runners`
(`status`, `upgrade`, `add`), opted-in sanitized private-repo findings with
temp-worktree path normalization and `code-mower audit-findings`, `clear_stale`
author exclusion with blank-line trailer resilience and single-pass exhaustive
`preflight`, GitHub-App-aware `doctor --adoption` (`--fix-branch-protection`
and owner-in-`*_BOT_AUTHORS` guard), release-event `resolve-run` binding,
independent exact-head review, publication without rebuilding, and canonical
reinstall. See the
[v1.9.0 qualification contract](v190-qualification.md).
