# Code Mower v1.12.0 Release Notes

v1.12.0 is a minor release on top of v1.11.2
(`7c9bdcb1aa5e963c35773912dafb06df3aa0b843`) upgrading the Antigravity CLI
audit runner to `agy 1.5.30` with Google-family model pinning and provenance
alignment (#1272 at `4edab8d7`), adding the opt-in Antigravity lane to local
`preflight` and multi-lane / pairwise `replay` with Git 2.41+ `--attr-source`
isolated diff verification (#1277 at `dd3c5538`), wiring opt-in
`CODE_MOWER_DELTA_CONTEXT` and structured delta review findings (#1276 at
`2ffa067f`, #1278 at `04cda7a4`), surfacing loud `*_BOT_AUTHORS` warnings in
`clear-stale` with an automatic human-owner check during `code-mower upgrade`
(#1273 / PR #1280 at `e1c7679d`), hardening `local-cli-audit.yml`
`prepare`-stage matrix filtering, `opened` `clear-stale` triggers,
`agent-pr-labeler`, custom clear-stale lane labels / dispatch payloads, and
`checks: read` on thin callers and the reusable gate (#1274, #1270 / PR #1281
at `0bde8366`), and hardening `p2_gate_bridge.py` (`@<ref>` workflow path
matching and explicit zero-CI repo graduation via `ci_workflows: []`) and
`p2_cap.py` (relocation provenance chaining, path-escalated P2 cap retention,
and explicit `p2_round_limit: 6` in `code-mower.yml`) (#1275, #1268 / PR #1282
at `b5562af0`). It preserves the existing v1.11.2 single-owner workflow
separation, delta fix-round audit, companion-bot scaffolder, GraphQL
`timelineItems` override, privacy, Slack, Board, Graphify, runner-management,
thin-profile, and hosted-service boundaries.

## What changed

- **Antigravity CLI runner upgrade (`agy 1.5.30`) with Google model pinning and provenance alignment (#1272 at `4edab8d7`).**
  Upgrades `src/code_mower/antigravity_cli_audit_pr.py` from the legacy
  `--dangerously-skip-permissions` wrapper to `agy 1.5`'s read-only
  `--sandbox --mode plan --output-format json --json-schema` contract with an
  explicit `unsandboxed(*)` session deny rule, enforces Google-family
  (`gemini-*`) model pinning (`gemini-4-neon-high` default) to preserve
  cross-vendor independence, aligns `CODE_MOWER_ANTIGRAVITY_MODEL` /
  `ANTIGRAVITY_MODEL` env precedence and default model provenance across
  `provider_registry.py`, `templates/providers.yml`,
  `templates/code-mower.example.yml`, and `campaign_adapters.py`, fails closed
  on non-`SUCCESS` JSON envelopes, enforces `Decimal`-safe schema validation
  and the blocked-finding invariant, validates blocking diff citations against
  full-diff UTF-8 byte offsets within `max_diff_bytes`, and preserves legacy
  lenient verdict validation for `gemini-cli-audit` in
  `gemini_cli_audit_pr.py`.
- **Opt-in Antigravity lane in local `preflight` and multi-lane / pairwise `replay` (#1277 at `dd3c5538`).**
  Adds explicit opt-in Antigravity lane execution and generalized multi-lane
  plus pairwise cross-vendor comparison metrics in `src/code_mower/preflight.py`
  and `src/code_mower/replay.py`, isolates local and historical diffs in a bare
  `GIT_DIR` with Git 2.41+ `--attr-source` (failing closed on older Git or
  ambient `.gitattributes`, with batched partial-clone blob hydration), checks
  exact blob line coverage for renames, copies, and mode changes, and requires
  diff-verified `(file, line)` citations before entering shared cross-vendor
  matches.
- **Opt-in `CODE_MOWER_DELTA_CONTEXT` forwarding and live structured delta findings (#1276 at `2ffa067f`, #1278 at `04cda7a4`).**
  Forwards repository variable `vars.CODE_MOWER_DELTA_CONTEXT` via
  `CODE_MOWER_DELTA_CONTEXT_VAR` in `.github/workflows/local-cli-audit.yml`
  and `src/code_mower/templates/workflows/self-hosted-local-audit.yml.j2`
  without clobbering runner-level env settings when the repository variable is
  unset, records the `v1.11.2` reverse baseline in
  `upgrade_workflow_baselines.json`, and enables
  `publication.include_structured_findings: true` in `code-mower.yml` so
  attested workflow comments carry `CODE_MOWER_DELTA_ENVELOPE` and
  `blocker_details_sha256` for live delta re-audits.
- **Loud `*_BOT_AUTHORS` `clear-stale` warnings, automatic human-owner upgrade check, and dispatch payload scoping (#1273, #1270 / PR #1280 at `e1c7679d`).**
  Keeps `clear_stale.py` fail-closed while emitting a loud `::warning::`
  annotation to stderr with the exact `gh variable set` remediation and
  `human_author_in_bot_authors: true` in `--json` when `identity_branch_conflict`
  triggers for a human PR author listed in `*_BOT_AUTHORS`; runs a best-effort
  `check_trusted_bot_authors_human_owner` check during both standard and
  `--pin-only` `code-mower upgrade` runs; and restricts `"lane"` in
  `repository_dispatch` `client_payload` strictly to `code-mower-local-review`
  so custom dispatch events receive only `{pr_number, head_sha}`.
- **`prepare`-stage matrix filtering, `opened` `clear-stale` trigger, and workflow template hardening (#1274, #1270 / PR #1281 at `0bde8366`).**
  Filters the `local-cli-audit.yml` / `self-hosted-local-audit.yml.j2` matrix
  at the `prepare` stage so skipped lanes never spin up runner jobs, adds
  `opened` to `review-clear-stale.yml.j2` and `.github/workflows/{claude,codex}-clear-stale.yml`,
  hardens `code-mower-agent-pr-labeler.yml(.j2)` and custom clear-stale lane
  label handling, and wires `checks: read` into `code-mower-thin.yml.j2` and
  `.github/workflows/code-mower-gate-reusable.yml` while maintaining clean
  `upgrade_workflow_baselines.json` upgrades.
- **`p2_gate_bridge.py` `@<ref>` matching, zero-CI repo graduation, and `p2_cap.py` hardening (#1275, #1268 / PR #1282 at `b5562af0`).**
  Strips trailing GitHub `@<ref>` suffixes in `p2_gate_bridge.py` while
  preserving literal `.yml@` filenames, distinguishes explicit zero-CI
  `ci_workflows: []` (graduating when zero non-auxiliary runs/checks/statuses
  are failing or pending) from omitted `ci_workflows` (requiring PR-tied
  non-auxiliary CI success), hardens finding relocation provenance chaining and
  non-redacted title corroboration in `p2_cap.py`, retains P2 cap eligibility
  under path-escalated policies in `config.py`, accepts legacy pre-fix `.yml@`
  and zero-CI gate baselines cleanly on `upgrade` / thin conversion, and sets
  explicit `audit.p2_round_limit: 6` in `code-mower.yml`.

## Upgrade

Users already on `v1.11.2`, `v1.11.1`, `v1.11.0`, `v1.10.0`, or `v1.9.0`
installed in a PyPI-managed `uv tool`, `pipx`, or dedicated `pip` virtual
environment can upgrade directly after publication via `code-mower self-update`
(which also upgrades a detected local `audit-runner-venv` alongside the CLI
unless `--skip-runner-venv` is passed):

```bash
code-mower self-update --version 1.12.0
hash -r
code-mower --version
```

Users upgrading from `v1.8.0` or earlier (which predate `self-update`) should
upgrade one stable tool environment to `v1.12.0` after publication using the
exact pinned reinstall command for the installer that owns `code-mower`
(matching [Upgrade An Existing Repository](upgrade-existing-repo.md)):

- **uv tool:** `uv tool install --python 3.12 --reinstall --refresh-package code-mower code-mower==1.12.0`
- **pipx:** `PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==1.12.0` (with `export CODE_MOWER_PYTHON="$(command -v python3.12)"`)
- **pip (dedicated venv):** `"/path/to/code-mower-venv/bin/python" -m pip install --no-cache-dir --upgrade code-mower==1.12.0` (invoking the owning virtual environment's `bin/python` rather than ambient `python3.12`)

Confirm `hash -r`, `command -v code-mower` still identifies that installer, and
`code-mower --version` prints `code-mower 1.12.0` before refreshing repository
setup with `code-mower upgrade`:

```bash
code-mower upgrade --pin v1.12.0 --dry-run
code-mower doctor --adoption --repo OWNER/REPO --concise
```

Review `code-mower upgrade --pin v1.12.0 --dry-run` (including any
`*_BOT_AUTHORS` human-owner diagnostics) and retain `--pin v1.12.0` when
applying (`code-mower upgrade --pin v1.12.0`) so repositories pinned to
`v1.11.2` or earlier advance to `v1.12.0` (refreshing `local-cli-audit.yml`,
`code-mower-agent-pr-labeler.yml`, `*-clear-stale.yml`, `code-mower-thin.yml`,
`tools/clear_stale.py`, `tools/p2_cap.py`, and `tools/p2_gate_bridge.py` while
preserving repository-specific permissions, App-token bindings, wrappers, and
docs). Repositories without `code-mower.yml` that manage only a standalone pin
file and `.code-mower/AGENT_RULES.md` can run
`code-mower upgrade --pin v1.12.0 --pin-only --dry-run` (and apply without
`--dry-run`). Multi-repo self-hosted runner fleets can be inspected or upgraded
with `code-mower runners status` and `code-mower runners upgrade`. Auto-merge
remains off until the repository owner adds the configured label to a PR.
Optional extras (`[acp]`, `[github-app]`, `[coworker]`) remain opt-in and
outside the base dependency set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.11.2 upgrade and disposable rollback, `code-mower
self-update` and automatic runner-venv upgrade from `v1.11.2` to `v1.12.0`,
`agy 1.5.30` Antigravity CLI runner Google-family model pinning and
diff-citation validation (#1272), opt-in Antigravity local `preflight` and
`replay` with Git 2.41+ `--attr-source` diff isolation (#1277), opt-in
`CODE_MOWER_DELTA_CONTEXT` local CLI audit forwarding and structured delta
findings (#1276, #1278), `clear-stale` `*_BOT_AUTHORS` `::warning::`
annotations, automatic `code-mower upgrade` human-owner check, and dispatch
payload scoping (#1273 / PR #1280), `prepare`-stage matrix filtering, `opened`
`clear-stale` trigger, `agent-pr-labeler` hardening, custom clear-stale lane
labels, and `checks: read` on thin callers / reusable gate (#1274, #1270 / PR
#1281), `p2_gate_bridge.py` `@<ref>` matching, zero-CI repo P2 graduation
(`ci_workflows: []`), and `p2_cap.py` relocation / path-escalated P2 cap
hardening (#1275, #1268 / PR #1282), release-event `resolve-run` binding,
independent exact-head review, publication without rebuilding, and canonical
reinstall. See the [v1.12.0 qualification contract](v1120-qualification.md).
