# Code Mower v1.14.0 Release Notes

v1.14.0 is a minor release on top of v1.12.0
(`3db67b2a7c700e3cae3d0cbeb836ad46205cba62`, intentionally skipping `v1.13`)
delivering unified thin reusable PR operations and fleet workflow migration
(`pr_ops.py`, `.github/workflows/code-mower-pr-ops-reusable.yml`, the 22-line
caller template, and `code-mower upgrade --to-thin-reusable` migrating copied
gate and PR-ops dispatchers onto thin reusable callers in #1297 at `a16cc8b5`
and #1304 at `fbc02357`), local and
hosted builder rules sync (`code-mower agent sync-rules` with `~/.grok/`
support, headless audit-runner safety guard, and Grok Bot guardrails in #1296
at `4ae1b704`), unified Cursor -> Grok Build vendor-family author exclusion
and provenance (`vendor_families.py`, `@Build` mentions, and Grok Build
`reconciler.py` wiring in #1294 at `d1e7404d` and #1303 at `05022137`),
Hosted Cloud Gate `/livez` boot resilience, per-repo `shadow`/`active`
single-writer modes, `code-mower/gate-shadow`, housekeeping check filtering,
`gate:override` parity, `gate.publisher` deferral, and `doctor` dual-writer
check (#1293 at `b42a77ff`, #1303 at `05022137`), P2 cap CI discovery and
relocation hardening, serialized graduation, `checks: read` thin caller wiring,
and `audit.protected_paths` with Round-6 owner check-in (#1295 at `800cd466`),
Claude sanitized read-only snapshot delta rounds and Antigravity `--effort` /
`--delta-context-file` hooks (#1298 at `bc93de55`), non-blocking Antigravity
(`gemini-4-neon-high`) shadow audit workflow on Mac Studio (#1285 at
`2dce1648`, #1287 at `9c696351`), curated CLI front-door commands
(`FIRST_USER_COMMANDS` = 12 daily commands) with 4 dead workflow templates
removed (#1292 at `2d9a1ffb`), `decisions.extract_audit_findings()` JSON
waiver parsing (#1303 at `05022137`), and vendor-agnostic `AGENTS.md` and
`CONTRIBUTING.md` (#1302 at `b7b02126`). It preserves the existing v1.12.0
single-owner workflow separation, delta fix-round audit, companion-bot
scaffolder, GraphQL `timelineItems` override, privacy, Slack, Board, Graphify,
runner-management, thin-profile, and hosted-service boundaries.

## What changed

- **Unified reusable PR operations and thin-reusable workflow migration (#1297 at `a16cc8b5`, #1304 at `fbc02357`, Ref #1288; supersedes #1283, #1270; follow-up #1305 for `v1.15.0`).**
  Adds `src/code_mower/pr_ops.py`, `.github/workflows/code-mower-pr-ops-reusable.yml`,
  and `src/code_mower/templates/workflows/code-mower-pr-ops-caller.yml.j2` (a
  22-line caller) alongside `code-mower upgrade --to-thin-reusable`
  (`--reusable-ref`, `--apply`) in `src/code_mower/upgrade.py`. The migration
  writes `code-mower-gate.yml` and `code-mower-pr-ops.yml`, removes superseded
  unmodified dispatcher workflows (`code-mower-agent-pr-labeler.yml` and
  `local-audit-request.yml` when not needed for non-merge-authority advisory
  `local_cli` lanes, plus `local-cli-audit.yml` and
  `local-audit-publication.yml` on zero-`local_cli` repos, and unreferenced
  verified `tools/` mirrors), and retains any other existing workflows whose
  events are not covered by `code-mower-pr-ops.yml` (such as scheduled
  health/status workflows, `*-clear-stale.yml` or labeler workflows when
  present, `local-cli-audit.yml` and `local-audit-publication.yml` on
  `local_cli` repos, and custom repo workflows), while enforcing the `v1.14.0+`
  SemVer floor (or
  40-hex SHA), full upstream `workflow_call` input/secret/permission contract
  validation, unmodified-baseline verification, and fail-closed
  dispatcher/profile overlap checks.
- **Builder rules sync CLI (`code-mower agent sync-rules`) (#1296 at `4ae1b704`, Closes #1290).**
  Adds `src/code_mower/agent_sync_rules.py` and CLI wiring in `cli.py` /
  `agent_setup.py` to synchronize Code Mower builder instructions across local
  and hosted builder configurations (including `~/.grok/` support), guarded by
  a headless audit-runner safety check and Grok Bot guardrails.
- **Unified Cursor -> Grok Build vendor family, provenance aliases, and reconciler wiring (#1294 at `d1e7404d`, #1303 at `05022137`, Closes #1247, #1291).**
  Adds `src/code_mower/vendor_families.py` to close the Cursor -> Grok Build
  author-exclusion seam across `audit_labeler_lib.py`, `builder_lineage.py`,
  `clear_stale.py`, `init.py`, `preflight.py`, `provider_registry.py`,
  `adapters/cursor_bugbot.py`, and `github_app/reconciler.py`, adds `@Build`
  mentions, and refreshes `docs/builders-grok-cursor.md`,
  `docs/provider-matrix.md`, and `docs/quickstart.md`.
- **Hosted Cloud Gate resilience, single-writer modes, `gate.publisher`, JSON waiver parsing, and dual-writer `doctor` check (#1293 at `b42a77ff`, #1303 at `05022137`, Ref #1288).**
  Adds `/livez` boot resilience in `docker/gate.Dockerfile` and
  `github_app/`, per-repo `shadow`/`active` single-writer modes,
  `code-mower/gate-shadow`, housekeeping check filtering, and `gate:override`
  parity in `github_app/reconciler.py` / `profiles.py` / `client.py`, plus
  `decisions.extract_audit_findings()` JSON waiver parsing in
  `src/code_mower/decisions.py` and `tools/decisions.py`, `gate.publisher`
  deferral in `config.py` / `.github/workflows/code-mower-gate-reusable.yml`,
  and a `doctor` dual-writer check in `doctor_checks/github.py` and
  `doctor_checks/github_repo.py`.
- **P2 cap CI discovery, serialized graduation, and Round-6 protected-path check-in (#1295 at `800cd466`, Ref #1288, #1284).**
  Hardens CI discovery and finding relocation in `p2_cap.py` and
  `p2_gate_bridge.py`, deduplicates/serializes P2 graduation in
  `p2_graduation.py`, wires `checks: read` on thin callers and gate workflows,
  and adds `audit.protected_paths` with Round-6 owner check-in across
  `config.py`, `agent_rules.py`, `init.py`, and gate templates/workflows.
- **Claude bounded-snapshot delta mode and Antigravity effort/delta hooks (#1298 at `bc93de55`).**
  Enables Claude sanitized read-only snapshot delta rounds in
  `claude_audit_pr.py` and `delta_prompt.py`, and adds Antigravity `--effort`
  and `--delta-context-file` hooks in `antigravity_cli_audit_pr.py` and
  `preflight.py`.
- **Non-blocking Antigravity shadow audit workflow on Mac Studio (#1285 at `2dce1648`, #1287 at `9c696351`).**
  Adds `.github/workflows/antigravity-shadow-audit.yml`,
  `tools/antigravity_shadow_helper.py`, and `tools/run_antigravity_audit_pr.sh`
  running non-blocking `gemini-4-neon-high` shadow audits on Mac Studio with
  clean-HOME ambient hook/plugin checks, token-isolated `agy` probes, and
  `scripts/dev-python` execution on macOS runners.
- **Curated CLI front-door commands, template pruning, and vendor-agnostic contributor docs (#1292 at `2d9a1ffb`, #1302 at `b7b02126`).**
  Curates `FIRST_USER_COMMANDS` (12 daily commands) in `cli.py`, removes 4
  dead workflow templates (`-407` net LOC across package manifest and
  baselines), and makes `AGENTS.md` and `CONTRIBUTING.md` vendor-agnostic
  across all supported builders.

## Upgrade

Users already on `v1.12.0`, `v1.11.2`, `v1.11.1`, `v1.11.0`, `v1.10.0`, or
`v1.9.0` installed in a PyPI-managed `uv tool`, `pipx`, or dedicated `pip`
virtual environment can upgrade directly after publication via
`code-mower self-update` (which also upgrades a detected local
`audit-runner-venv` alongside the CLI unless `--skip-runner-venv` is passed):

```bash
code-mower self-update --version 1.14.0
hash -r
code-mower --version
```

Users upgrading from `v1.8.0` or earlier (which predate `self-update`) should
upgrade one stable tool environment to `v1.14.0` after publication using the
exact pinned reinstall command for the installer that owns `code-mower`
(matching [Upgrade An Existing Repository](upgrade-existing-repo.md)):

- **uv tool:** `uv tool install --python 3.12 --reinstall --refresh-package code-mower code-mower==1.14.0`
- **pipx:** `PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==1.14.0` (with `export CODE_MOWER_PYTHON="$(command -v python3.12)"`)
- **pip (dedicated venv):** `"/path/to/code-mower-venv/bin/python" -m pip install --no-cache-dir --upgrade code-mower==1.14.0` (invoking the owning virtual environment's `bin/python` rather than ambient `python3.12`)

Confirm `hash -r`, `command -v code-mower` still identifies that installer, and
`code-mower --version` prints `code-mower 1.14.0` before refreshing repository
setup with `code-mower upgrade` (use `--pin v1.14.0 --dry-run` for
copied-workflow repos, or `--to-thin-reusable --reusable-ref v1.14.0` for repos
already using `code-mower-pr-ops.yml` or migrating to thin reusable callers):

```bash
# Copied-workflow repositories (no code-mower-pr-ops.yml yet):
code-mower upgrade --pin v1.14.0 --dry-run

# Repositories already using code-mower-pr-ops.yml (or migrating to thin reusable callers):
code-mower upgrade --to-thin-reusable --reusable-ref v1.14.0

code-mower doctor --adoption --repo OWNER/REPO --concise
```

Review `code-mower upgrade --pin v1.14.0 --dry-run` (including any
`*_BOT_AUTHORS` human-owner diagnostics) and
`code-mower doctor --adoption --repo OWNER/REPO --concise` (including any
dual-writer gate diagnostics), then retain `--pin v1.14.0` when applying
(`code-mower upgrade --pin v1.14.0`) so copied-workflow repositories pinned to
`v1.12.0` or earlier advance to `v1.14.0`. Repositories already migrated to
thin reusable callers (`code-mower-pr-ops.yml` present) should instead run
`code-mower upgrade --to-thin-reusable --reusable-ref v1.14.0` (add `--apply`
after reviewing the dry-run plan) so removed workflows are not recreated.
Repositories migrating copied multi-workflow setups to the thin reusable
callers (`code-mower-gate.yml` + `code-mower-pr-ops.yml`) use the same
`code-mower upgrade --to-thin-reusable --reusable-ref v1.14.0` command
(dry-run by default; pass `--apply` after reviewing the plan; `--apply`
requires authenticated `gh` CLI access to verify the upstream `workflow_call`
contracts on `codemower-ai/code-mower`, and `code-mower-pr-ops.yml` requires
`DISPATCH_TOKEN` or GitHub App `CODE_MOWER_APP_ID` /
`CODE_MOWER_APP_PRIVATE_KEY` repository secrets to trigger downstream
workflows and `repository_dispatch`). The upgrader replaces
`code-mower-gate.yml`, writes `code-mower-pr-ops.yml`, removes unmodified
superseded dispatchers (`code-mower-agent-pr-labeler.yml` and
`local-audit-request.yml`, except when `local-audit-request.yml` dispatches
non-merge-authority advisory `local_cli` lanes; if either dispatcher is
retained because of local customizations or references from another workflow,
`--to-thin-reusable` warns on dry-run and fails closed on `--apply` until the
overlapping dispatcher is reconciled or removed, and `local-cli-audit.yml` /
`local-audit-publication.yml` are removed only on zero-`local_cli` repos)
along with
unreferenced verified `tools/` mirrors, and retains any other existing
workflows whose events are not covered by `code-mower-pr-ops.yml` (such as
scheduled health/status workflows, `*-clear-stale.yml` or labeler workflows
when present, `local-cli-audit.yml` / `local-audit-publication.yml` on
`local_cli` repos, and custom repo workflows). Repositories
without `code-mower.yml` that manage only a standalone pin file and
`.code-mower/AGENT_RULES.md` can run
`code-mower upgrade --pin v1.14.0 --pin-only --dry-run` (and apply without
`--dry-run`). Multi-repo self-hosted runner fleets can be inspected or upgraded
with `code-mower runners status` and `code-mower runners upgrade`, and local
or hosted builder rule files can be synchronized with
`code-mower agent sync-rules`. Auto-merge remains off until the repository
owner adds the configured label to a PR. Optional extras (`[acp]`,
`[github-app]`, `[coworker]`) remain opt-in and outside the base dependency
set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.12.0 upgrade and disposable rollback, `code-mower
self-update` and automatic runner-venv upgrade from `v1.12.0` to `v1.14.0`,
unified `pr_ops.py` reusable PR-ops caller and `code-mower upgrade
--to-thin-reusable` fleet workflow migration (#1297, #1304),
`code-mower agent sync-rules` with `~/.grok/` support and headless audit-runner
guards (#1296), unified `vendor_families.py` Cursor -> Grok Build
author-exclusion and reconciler wiring (#1294, #1303), Hosted Cloud Gate
`/livez` boot resilience, per-repo `shadow`/`active` single-writer modes,
`gate.publisher` deferral, `decisions.extract_audit_findings()` JSON waivers,
and `doctor` dual-writer detection (#1293, #1303), P2 cap CI discovery,
serialized graduation, and `audit.protected_paths` Round-6 owner check-in
(#1295), Claude bounded-snapshot delta mode and Antigravity `--effort` /
`--delta-context-file` hooks (#1298), Mac Studio Antigravity shadow audit
workflow (#1285, #1287), curated CLI front-door commands and dead template
removal (#1292), vendor-agnostic `AGENTS.md` / `CONTRIBUTING.md` (#1302),
release-event `resolve-run` binding, independent exact-head review, publication
without rebuilding, and canonical reinstall. See the
[v1.14.0 qualification contract](v1140-qualification.md).
