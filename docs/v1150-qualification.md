# v1.15.0 qualification contract and evidence matrix

This document defines the immutable acceptance contract for #1159 (`v1.15.0`).
Observed results belong on #1159, the release pull request, and the GitHub
Release. Do not edit qualified source to insert later results or private data.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The release PR actual `mergeCommit.oid` after independent exact-head review, CI, and the authoritative gate |
| Candidate | First successful attempt of `Code Mower Immutable Candidate`, dispatched on `main` while `GITHUB_SHA` equals that merge SHA |
| Artifacts | Retained `code_mower-1.15.0-py3-none-any.whl`, `code_mower-1.15.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v1.15.0` tag, retained candidate run verified via `scripts/release_candidate.py resolve-run`, production publication run, non-publishing release-event run, and byte-identical GitHub assets |
| Installed release | Canonical PyPI download whose version and SHA-256 match the accepted candidate |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source | v1.14.0 (#1307, `b6b3c48b445af00d5cceaa2d370b1f9f3955375d`), #1308 (`e270b8e782f86d6cabbb5335b7831033c06f0489`, Closes #1299), #1309 (`f84482295099cf11ecaf7cb89415d46fef826edd`, Closes #1300), #1315 (`c8bb80aee39ec15fd5ac0be7b45cbd20f22d60de`, Closes #1178), #1316 (`4b9a3d2bbf9ea0f5f09a0219b71baae35b5b4cec`, Closes #1301), #1314 (`d733334e03f2c0f345156f2bed88832696ce72ba`), #1317 (`f609f39ea6082c2f184a25ce55c294150e46a062`), #1318 (`7a03c63a9c197f0f22765bb8d0782818e24be262`, Supersedes #1289), #1311 (`1c794632bb5f3f6d4a3ebf0c102b1c14006e67cf`), #1312 (`e93683bc91c43e1577d61c4c71d9a3a147f00b0f`), #1313 (`8945922b5e4c96d5e695f15c999fc43b0eb64bb4`), #1310 (`845c53e165ff660c68397a177880b7a64a682fff`, Closes #1305), and #1319 (`7c01f286052abda06024927b868f616b215fb1ae`) are ancestors; release text is final; privacy, documentation lifecycle, package inventory, Python 3.12 through 3.14, wheel rehearsal, independent exact-head review, and gate pass |
| Fresh install | The exact wheel installs in a disposable Python 3.12 environment, reports `code-mower 1.15.0`, and creates no product state or service by default; optional extras (`acp`, `github-app`, `coworker`) stay outside base dependencies |
| Upgrade and rollback | A canonical v1.14.0 wheel (`1db9f1e39971c4600196b861c235ee503ee21565b50db5d6a0514c89ef6dba5e`; sdist `ac25d77c2a1dec3cb9f438cf37e611ad08eaae1b5550ee38d9025d5894b9a62b`) upgrades to the exact candidate and can be restored in disposable state while preserving synthetic operator state |
| Self-update, runner chaining, & `doctor --fleet` | Pre-publication offline installed-wheel rehearsal verifies retained `code_mower-1.15.0-py3-none-any.whl` SHA-256 against `candidate.json`, runs base-install checks (`code-mower 1.15.0`, `site-packages` import containment, CLI `--help`), and runs exact-`$RELEASE_SHA` `tests/test_self_update.py`, `tests/test_runners.py`, `tests/test_doctor_fleet.py`, `tests/test_preflight.py`, `tests/test_codex_audit_pr.py`, and `tests/test_claude_audit_pr.py` (with `tests/lineage_consumer_fixtures.py`); `self_update.py` chains `--sync-rules` and `--runners-host` (#1311) and `doctor_fleet.py` implements `code-mower doctor --fleet` (#1313) |
| Hosted Cloud Gate full policy & PR-ops parity | `github_app/policy_parity.py`, `github_app/pr_ops_parity.py`, `github_app/profiles.py` (`active_pr_ops`), and `github_app/reconciler.py` verify `CODE_MOWER_DECISION` waivers, `p2_round_limit` graduation, Round-6 protected-path owner check-in, `agent-pr-labeler` check classification, and bounded `issues: write` PR label/clear-stale reconciliation without `contents` or merge authority (#1312, #1314, #1319, `tests/test_github_app_policy_parity.py`, `tests/test_github_app_pr_ops_parity.py`, `tests/test_github_app.py`) |
| Cloud audit lane, `#1178` calibration suite, & Wave 0 hardening | `cloud_audit_lane.py` and `templates/workflows/cloud-audit-ubuntu.yml.j2` pass security, `actionlint`, and manifest checks (#1317, `tests/test_cloud_audit_lane.py`); `calibration_suite.py` and `replay.py --benchmark` pass 6-class seeded calibration, 4-bucket cost coverage, and drift checks (#1315, `tests/test_calibration_suite.py`); `agent_setup.py`, `agent_sync_rules.py`, `p2_gate_bridge.py`, `builder_lineage.py`, `p2_cap.py`, `upgrade.py`, gate workflows, and `actions/create-github-app-token` v3.4.0 pins pass regression tests (#1308, #1309, #1310, #1316, #1318) |
| Release-event binding | Release-event runs derive the unique attempt-1 candidate run via paginated `scripts/release_candidate.py resolve-run` (verifying `total_count` completeness), paired with remote `refs/tags/v1.15.0` commit peel verification, with zero reliance on retired cross-release variables |
| Unchanged product boundary | Single-owner workflow separation, thin reusable gate and PR-ops callers, `agent sync-rules`, `vendor_families.py`, delta fix-round audits, companion-bot scaffolding, GraphQL `timelineItems` override verification, Board, Graphify, Slack, lifecycle telemetry, cloud schemas, provider authority, GitHub App gate, runner fleet management, and privacy behavior remain compatible with v1.14.0 |
| Publish and reinstall | Retained `candidate.json` and `rehearsal.json` verification, `resolve-run` uniqueness checks, release-identity verification on `$RELEASE_SHA`, and explicit repository-owner approval precede tagging `v1.15.0`; completed no-publish verification precedes `publish_pypi=true`; completed PyPI publication, canonical PyPI digest parity, `CODE_MOWER_*_PUBLISH == false`, and re-verified candidate precede creating the GitHub Release; publication does not rebuild; `release`-event run verifies the same candidate with both publication jobs skipped; GitHub and PyPI assets match byte-for-byte; canonical reinstall matches release identity |

The candidate normally soaks for at least 24 hours and receives two independent
clean install or upgrade passes. A shortened soak is permitted only if #1159
records the reason, risk, exact independent evidence, and rollback plan before
publication.

Raw source, diffs, prompts, transcripts, provider output, credentials, local
paths, private graph data, Slack content, and Board/session state remain local.

Follow [the v1.15.0 runbook](v1150-release-runbook.md). Any source or packaged
document change after candidate creation invalidates the candidate. A failed,
missing, expired, rerun, or ambiguous candidate is a stop and does not authorize
a replacement build without newly reviewed release source.
