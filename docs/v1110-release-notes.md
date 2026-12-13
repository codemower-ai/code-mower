# Code Mower v1.11.0 Release Notes

v1.11.0 delivers fail-closed delta-only fix-round audits, bounded autonomous
`P2` round-limit graduation, turnkey companion-bot scaffolding, and
reverse-paginated GraphQL `gate:override` resilience on top of v1.10.0:
immutable `CODE_MOWER_DELTA_ENVELOPE` metadata with verified local-archive
`blocker_details_sha256` hydration for fix-round audits, anti-gaming
`audit.p2_round_limit` evaluation (default `6`, `p2_limit_require_owner: false`,
`p2_followup_issue: auto`) with live standalone and reusable gate wiring and
idempotent follow-up issue creation, `code-mower companion init` for Devin Bot
and Grok Bot, and unified reverse-paginated GraphQL `timelineItems` override
verification plus v1.10.0 follow-up polish. It preserves the existing v1.10
privacy, Slack, Board, Graphify, runner-management, thin-profile, and
hosted-service boundaries.

## What changed

- **Fail-closed delta-only fix-round audits (#1250, #1253, #1257, #1259).**
  Adds `src/code_mower/delta_envelope.py` (`AuditEnvelope`, deterministic
  `compute_policy_digest`, tamper-checked `CODE_MOWER_DELTA_ENVELOPE` marker
  serialization/parsing, and fail-closed `evaluate_delta_eligibility`),
  `src/code_mower/delta_prompt.py` (hardened read-only `inspect_git_delta` with
  `--no-replace-objects`, `--no-optional-locks`, strict UTF-8 decoding, C-quoted
  path unescaping, omitted-binary and `160000` submodule-gitlink rejection,
  unchanged merge-base verification, `render_delta_prompt_section`,
  `build_delta_review_plan`, and strict CommonMark `## Prior Blocker
  Dispositions` verification), and live fix-round wiring across
  `codex_audit_pr.py`, `claude_audit_pr.py`, `audit_publication.py`, and synced
  `tools/audit_publication.py`. Live Codex fix rounds execute in an isolated
  wrapper temp directory with read-only PR worktree access, verify archived
  blocker prose via canonical `blocker_details_sha256`, reject truncated or
  missing prior blocker details, require explicit `RESOLVED:` dispositions for
  every prior blocker before accepting a delta `PASS` (falling back to a full
  audit on incomplete dispositions and withholding reusable envelopes on
  `BLOCKED` delta rounds), honor `include_delta_context: false` and
  private-evidence opt-outs, and write delta provenance metadata atomically;
  tool-less Claude fails closed with `DELTA_WORKTREE_ACCESS_REQUIRED` while
  still emitting `CODE_MOWER_DELTA_ENVELOPE` on full audits.
- **Bounded `audit.p2_round_limit` anti-gaming graduation and live gate bridge (#1252, #1254, #1258, #1260).**
  Adds `audit.p2_round_limit` (default `6`), `audit.p2_limit_require_owner`
  (default `false`), and `audit.p2_followup_issue` (default `auto`) in trusted
  default-branch `code-mower.yml`, paired with `src/code_mower/p2_cap.py`
  (strict 40-char SHA and per-subset historical-minimum anti-gaming progress
  accounting across renames and skipped CI-failing heads, with an unbypassable
  `P0`/`P1`/CI safety floor), `src/code_mower/p2_graduation.py` (fail-closed
  `execute_p2_graduation`, file-locked idempotent follow-up issue creation and
  cross-runner duplicate comment/issue reconciliation), and
  `src/code_mower/p2_gate_bridge.py` wired into standalone
  (`code-mower-gate.yml.j2`, `.github/workflows/code-mower-gate.yml`) and
  reusable (`.github/workflows/code-mower-gate-reusable.yml`) gates with
  `CODE_MOWER_P2_CAP_JSON`, PR-bound CI workflow verification, automatic PR CI
  `workflow_run` trigger discovery, and opt-in read-only
  `CODE_MOWER_GATE_CHECKS_TOKEN` forwarding for `v1.11.0+` thin callers.
- **Turnkey companion-bot scaffolder (`code-mower companion init`) (#1251, #1256).**
  Adds `src/code_mower/companion.py` and the `code-mower companion init` CLI
  command to scaffold Devin Bot and Grok Bot companion instructions directly
  from the canonical `integrations/devin-bot/` and `integrations/grok-bot/`
  templates (packaged into wheels, sdists, Docker images, and standalone
  materialized packages with zero prose duplication), with automatic
  `github.com` remote slug and default-branch detection, multi-repo
  `code-mower.yml` matching, read-only `--check` drift detection, atomic
  updates, and strict symlink/path containment.
- **Reverse-paginated GraphQL `timelineItems` `gate:override` fix and v1.10.0 polish (#1247, #1255).**
  Switches `code-mower-gate.yml.j2`, `.github/workflows/code-mower-gate.yml`,
  and `.github/workflows/code-mower-gate-reusable.yml` to a unified
  reverse-paginated GraphQL `timelineItems(last: 100, before: $before, ...)`
  query (avoiding GitHub's ~310-event combined timeline cap dropping recent
  `gate:override` or force-push events on long-lived PRs) with strict
  SHA-bound head-move verification and fail-closed REST supplementation. Also
  adds competing gate-workflow detection in
  `doctor_checks/provider_review_hygiene.py`, distinguishes confirmed remote
  workflow absence from lookup failures in `lane_status.py`, adds `--repo` /
  `--pr` flags to direct audit CLI examples in `docs/thin-onboarding.md`, and
  overrides per-submodule `submodule.<name>.ignore` rules cleanly in native
  `codex exec review` fallback (`codex_audit_pr.py`).

## Upgrade

Users already on `v1.10.0` (or `v1.9.0`) installed in a PyPI-managed `uv tool`,
`pipx`, or dedicated `pip` virtual environment can upgrade directly after
publication via `code-mower self-update` (which also upgrades a detected local
`audit-runner-venv` alongside the CLI unless `--skip-runner-venv` is passed):

```bash
code-mower self-update --version 1.11.0
hash -r
code-mower --version
```

Users upgrading from `v1.8.0` or earlier (which predate `self-update`) should
upgrade one stable tool environment to `v1.11.0` after publication using the
exact pinned reinstall command for the installer that owns `code-mower`
(matching [Upgrade An Existing Repository](upgrade-existing-repo.md)):

- **uv tool:** `uv tool install --python 3.12 --reinstall --refresh-package code-mower code-mower==1.11.0`
- **pipx:** `PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==1.11.0` (with `export CODE_MOWER_PYTHON="$(command -v python3.12)"`)
- **pip (dedicated venv):** `"/path/to/code-mower-venv/bin/python" -m pip install --no-cache-dir --upgrade code-mower==1.11.0` (invoking the owning virtual environment's `bin/python` rather than ambient `python3.12`)

Confirm `hash -r`, `command -v code-mower` still identifies that installer, and
`code-mower --version` prints `code-mower 1.11.0` before refreshing repository
setup with `code-mower upgrade`:

```bash
code-mower upgrade --pin v1.11.0 --dry-run
code-mower doctor --adoption --repo OWNER/REPO --concise
```

Review `code-mower upgrade --pin v1.11.0 --dry-run` and retain `--pin v1.11.0`
when applying (`code-mower upgrade --pin v1.11.0`) so repositories pinned to an
earlier release advance to `v1.11.0` (including standalone `tools/p2_*.py`
support helpers, `CODE_MOWER_P2_CAP_JSON`, and `v1.11.0` reusable-gate
`CODE_MOWER_GATE_CHECKS_TOKEN` forwarding where enabled) while
repository-specific permissions, App-token bindings, wrappers, and docs remain
intact. Repositories without `code-mower.yml` that manage only a standalone pin
file and `.code-mower/AGENT_RULES.md` can run
`code-mower upgrade --pin v1.11.0 --pin-only --dry-run` (and apply without
`--dry-run`). Repositories adopting Devin Bot or Grok Bot can scaffold
instructions with `code-mower companion init`. Multi-repo self-hosted runner
fleets can be inspected or upgraded with `code-mower runners status` and
`code-mower runners upgrade`. Auto-merge remains off until the repository owner
adds the configured label to a PR. Optional extras (`[acp]`, `[github-app]`,
`[coworker]`) remain opt-in and outside the base dependency set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.10.0 upgrade and disposable rollback, `code-mower
self-update` and automatic runner-venv upgrade from `v1.10.0` to `v1.11.0`,
fail-closed delta-only fix-round audits (`delta_envelope.py`,
`delta_prompt.py`, live Codex/Claude wiring, and `blocker_details_sha256`
archive verification), bounded `audit.p2_round_limit` anti-gaming evaluation
and live standalone/reusable gate graduation (`p2_cap.py`, `p2_graduation.py`,
`p2_gate_bridge.py`), `code-mower companion init` for Devin Bot and Grok Bot
(`companion.py`), reverse-paginated GraphQL `timelineItems` `gate:override`
verification and v1.10.0 polish, release-event `resolve-run` binding,
independent exact-head review, publication without rebuilding, and canonical
reinstall. See the
[v1.11.0 qualification contract](v1110-qualification.md).
