# Code Mower v1.15.0 Release Notes

v1.15.0 is a minor release on top of v1.14.0
(`b6b3c48b445af00d5cceaa2d370b1f9f3955375d`) delivering Hosted Cloud Gate full
policy and PR-ops parity (`github_app/policy_parity.py`,
`github_app/pr_ops_parity.py`, ADR-1096 v2 opt-in `active_pr_ops` profile in
`github_app/profiles.py`, `CODE_MOWER_DECISION` waivers, `p2_round_limit`
graduation and Round-6 protected-path check-in, and `agent-pr-labeler`
housekeeping classification in #1312 at `e93683bc`, #1314 at `d733334e`, and
#1319 at `7c01f286`), one-command fleet upgrades (`code-mower self-update
--sync-rules --runners-host` in #1311 at `1c794632`), deterministic fleet
consistency auditing (`code-mower doctor --fleet` in #1313 at `8945922b`),
an opt-in GitHub-hosted `ubuntu-latest` cloud audit lane
(`templates/workflows/cloud-audit-ubuntu.yml.j2`, `cloud_audit_lane.py` in
#1317 at `f609f39e`), the seeded cross-vendor calibration and orthogonality
benchmark suite with 4-bucket cost coverage and `code-mower replay --benchmark`
(`calibration_suite.py` in #1315 at `c8bb80ae`, Closes #1178), and Wave 0
hardening across `agent_setup.py` / `agent_sync_rules.py` (#1308 at `e270b8e7`,
Closes #1299), `p2_gate_bridge.py` / `builder_lineage.py` (#1309 at `f8448229`,
Closes #1300), `upgrade.py` / `p2_cap.py` (#1310 at `845c53e1`, Closes #1305),
gate base-edit invalidation, protected-path check-in guard, and actionable
unlabeled auto-merge status (#1316 at `4b9a3d2b`, Closes #1301), and an atomic
`actions/create-github-app-token` `v2.2.2 -> v3.4.0` pin upgrade with
`NODE_USE_ENV_PROXY: "1"` (#1318 at `7a03c63a`, Supersedes #1289). It preserves
the existing v1.14.0 single-owner workflow separation, thin reusable caller,
delta fix-round audit, companion-bot scaffolder, GraphQL `timelineItems`
override, privacy, Slack, Board, Graphify, runner-management, and hosted-service
boundaries.

## What changed

- **Hosted Cloud Gate policy parity and opt-in ADR-1096 v2 PR-ops parity module (#1312 at `e93683bc`, #1314 at `d733334e`, #1319 at `7c01f286`, Ref #1159, #1300).**
  Adds `src/code_mower/github_app/policy_parity.py` wired into
  `github_app/reconciler.py` and `github_app/client.py` for
  `CODE_MOWER_DECISION` JSON/KV waivers, `p2_round_limit` auto-graduation and
  Round-6 protected-path owner check-in, verified default-branch
  `code-mower.yml` / `CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON` policy loading,
  and `agent-pr-labeler` (`label`) internal housekeeping classification; adds
  the standalone `src/code_mower/github_app/pr_ops_parity.py` planner/executor
  and explicit opt-in ADR-1096 v2 `active_pr_ops` (`issues: write`, zero
  `contents` and zero merge authority) profile in `github_app/profiles.py` with
  a strict managed-label allowlist (kept file-disjoint from the default
  `reconciler.py` loop until operator service cutover).
- **One-command fleet upgrade (`code-mower self-update --sync-rules --runners-host`) (#1311 at `1c794632`, Ref #1159).**
  Chains local CLI self-update, local AI client rule sync
  (`agent_sync_rules`), and remote SSH runner fleet upgrade (`runners.py`)
  behind unified `--dry-run` / `--json` / `--check` semantics and shared
  sibling venv locking.
- **Deterministic fleet consistency audit (`code-mower doctor --fleet`) (#1313 at `8945922b`, Ref #1159).**
  Adds `src/code_mower/doctor_fleet.py` and `code-mower doctor --fleet` to
  audit workflow/package version pins across fleet repositories against PyPI
  and GitHub Releases, verify consistent repository variables and flag retired
  variables, report confirmed already-merged orphan branches (with opt-in
  CAS-guarded `--prune-merged-branches`), check local AI client rule sync,
  probe remote runner fleets, and verify Hosted Cloud Gate `/livez` and
  `/readyz`.
- **Opt-in GitHub-hosted `ubuntu-latest` cloud audit lane (#1317 at `f609f39e`, Ref #1159).**
  Adds `src/code_mower/templates/workflows/cloud-audit-ubuntu.yml.j2`,
  `src/code_mower/cloud_audit_lane.py`, and `code-mower init --cloud-audit-ubuntu`
  wiring for opt-in horizontal burst concurrency on `ubuntu-latest` with
  same-repo guards, clean isolated `$HOME`, strict vendor-family author
  exclusion, and standard attested `audit_publication` sealing.
- **Cross-vendor calibration benchmark suite and `code-mower replay --benchmark` (#1315 at `c8bb80ae`, Closes #1178, Ref #1159).**
  Adds `src/code_mower/calibration_suite.py` with a sanitized spoiler-free
  seeded corpus covering 6 canonical defect classes (`deadlock`, `bundle_leak`,
  `readonly_container`, `fail_open_validation`, `snapshot_race`,
  `rate_limit_starvation`) plus 2 clean controls, honest 4-bucket cost
  attribution and coverage (`builder_usd`, `reviewer_usd`, `ci_infra_usd`,
  `unmeasured_count`), model/harness/suite drift invalidation, and
  `code-mower replay --benchmark` JSON/Markdown scorecards.
- **Wave 0 papercut and workflow hardening (#1308 at `e270b8e7`, #1309 at `f8448229`, #1310 at `845c53e1`, #1316 at `4b9a3d2b`, #1318 at `7a03c63a`, Closes #1299, #1300, #1301, #1305, Supersedes #1289).**
  - Detects Antigravity live session env vars (`ANTIGRAVITY_AGENT`,
    `ANTIGRAVITY_CONVERSATION_ID`), clarifies `agent status` / `setup --help`,
    and adds Rule 7, multi-agent setup guidance, auto-merge guidance, and an
    immutable 5-line hosted UI pointer in `agent_sync_rules.py` (#1308).
  - Excludes `code-mower/gate-shadow` from `_gh_check_ci_passed`, adds
    pending-CI round-limit signaling, rechecks live PR refs before applying
    check-in labels, and preserves Grok/Cursor equivalent builder aliases in
    verified `builder_lineage.py` (#1309).
  - Hardens `upgrade.py --to-thin-reusable` shell dispatch parsing, reusable
    `workflow_call` input validation, and imported `tools/` mirror preservation,
    and tracks resolved prior `finding_id`s for same-file churn in `p2_cap.py`
    (#1310).
  - Hardens standalone, reusable, and thin gate workflows for base-branch
    `edited` stale-verdict invalidation, `bot_checkin_hold` non-fallthrough,
    actionable unlabeled pre-queued auto-merge status, and `grok-build` config
    aliases (#1316).
  - Atomically updates all `actions/create-github-app-token` pins from `v2.2.2`
    to `v3.4.0` with `NODE_USE_ENV_PROXY: "1"` across workflows, templates,
    `init.py`, `upgrade.py`, and tests (#1318).

## Upgrade

Users already on `v1.14.0`, `v1.12.0`, `v1.11.x`, `v1.10.0`, or `v1.9.0`
installed in a PyPI-managed `uv tool`, `pipx`, or dedicated `pip` virtual
environment can upgrade directly after publication via `code-mower self-update`,
then sync local AI client rules (once on `v1.15.0+`, future upgrades can chain
`--sync-rules` and `--runners-host <host>` in one command):

```bash
code-mower self-update --version 1.15.0
hash -r
code-mower --version
code-mower agent sync-rules
```

Users upgrading from `v1.8.0` or earlier should upgrade one stable tool
environment to `v1.15.0` after publication using the exact pinned reinstall
command for the installer that owns `code-mower` (matching
[Upgrade An Existing Repository](upgrade-existing-repo.md)):

- **uv tool:** `uv tool install --python 3.12 --reinstall --refresh-package code-mower code-mower==1.15.0`
- **pipx:** `PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==1.15.0`
- **pip (dedicated venv):** `"/path/to/code-mower-venv/bin/python" -m pip install --no-cache-dir --upgrade code-mower==1.15.0`

Confirm `hash -r` and `code-mower --version` prints `code-mower 1.15.0`, then
refresh repositories with `code-mower upgrade --to-thin-reusable --reusable-ref v1.15.0`
(or `code-mower upgrade --pin v1.15.0 --dry-run` for copied-workflow repos) and
audit fleet consistency with `code-mower doctor --fleet`. Optional extras
(`[acp]`, `[github-app]`, `[coworker]`) remain opt-in and outside the base
dependency set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.14.0 upgrade and disposable rollback, `code-mower
self-update --sync-rules --runners-host` (#1311), `code-mower doctor --fleet`
(#1313), Hosted Cloud Gate policy and PR-ops parity (#1312, #1314, #1319),
opt-in `ubuntu-latest` cloud audit lane (#1317), `#1178` calibration benchmark
suite and `code-mower replay --benchmark` (#1315), Wave 0 hardening (#1308,
#1309, #1310, #1316, #1318), release-event `resolve-run` binding, independent
exact-head review, publication without rebuilding, and canonical reinstall. See
the [v1.15.0 qualification contract](v1150-qualification.md).
