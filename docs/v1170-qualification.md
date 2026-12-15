# v1.17.0 qualification contract and evidence matrix

This document defines the immutable acceptance contract for #1332 (`v1.17.0`).
Observed results belong on #1332, the release pull request, and the GitHub
Release. Do not edit qualified source to insert later results or private data.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The release PR actual `mergeCommit.oid` after independent exact-head review, CI, and the authoritative gate |
| Candidate | First successful attempt of `Code Mower Immutable Candidate`, dispatched on `main` while `GITHUB_SHA` equals that merge SHA |
| Artifacts | Retained `code_mower-1.17.0-py3-none-any.whl`, `code_mower-1.17.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v1.17.0` tag, retained candidate run verified via `scripts/release_candidate.py resolve-run`, production publication run, non-publishing release-event run, and byte-identical GitHub assets |
| Installed release | Canonical PyPI download whose version and SHA-256 match the accepted candidate |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source | v1.16.0 (#1331, `26361d9461ab24faf9be61fb5260f3ceeace1646`), #1330 (`46455fe4973adeb3e616eec4241abf76becc440b`), #1333 (`5d7a76d825e65619ce1e0d63fcf90283accb7722`), #1335 (`ab3b40c8a16fb2baadb94738febcf878d2b346db`), #1334 (`5ca5e06037bc574dac01ec9131e1996906a98952`), #1339 (`6c7c6947ce3bd997641e54d531aa98a27ab3c91f`), #1336 (`a1bf0d33311eb3c5b58d885d876e37acdbaa32e8`), #1340 (`25d59728f6cbad290510db77d4ce669af10710fc`), #1341 (`edfdbe5918f4649af1786287d1cc38578bb5a14e`), #1343 (`e7618e408277d35cad862a7c87e3283583e2e755`), #1342 (`bb97e5551380b92263a223805f09aa20ae49a16e`), #1337 (`dc6cd36bf67158280d99f9580e50b26592cc5c2d`), and #1338 (`4df5427fd48065dea5931a62f0cdc2f1a771b056`) are ancestors; release text is final; privacy, documentation lifecycle, package inventory, Python 3.12 through 3.14, wheel rehearsal, independent exact-head review, and gate pass |
| Fresh install | The exact wheel installs in a disposable Python 3.12 environment, reports `code-mower 1.17.0`, and creates no product state or service by default; optional extras (`acp`, `github-app`, `coworker`) stay outside base dependencies |
| Upgrade and rollback | A canonical v1.16.0 wheel (`1370a3e1db081c71421cd8541af5c4d7667d0853ef69044075cf9c9f7679154a`; sdist `a622c280c410dc81f51da86fd27792f327e712463b503761c58fe689104700f6`) upgrades to the exact candidate and can be restored in disposable state while preserving synthetic operator state |
| Fleet DX, operator CLI, MCP server, & offline wheel rehearsal | Pre-publication offline installed-wheel rehearsal verifies retained `code_mower-1.17.0-py3-none-any.whl` SHA-256 against `candidate.json`, runs base-install checks (`code-mower 1.17.0`, `site-packages` import containment, CLI `--help`), and runs exact-`$RELEASE_SHA` `tests/test_doctor_fleet.py`, `tests/test_mcp_server.py`, `tests/test_preflight.py`, `tests/test_delta_audit.py`, and `tests/test_delta_prompt.py` (with `tests/lineage_consumer_fixtures.py`), while checkout-backed exact-`$RELEASE_SHA` worktree verification covers `tests/test_policy_profiles.py` and `tests/test_decisions.py`; `doctor_fleet.py` implements credential readiness, `--fix-orphans`, `fleet init-config`, and `fleet upgrade` (#1338), `policy_profiles.py` and `decisions.py` implement `policy show`, `gate explain`, and 1-command SHA-bound `decide` shortcuts (#1341), and `mcp_server.py` serves read-only `audit_verdict_get`, `gate`, `calibration_report`, and `doctor` while rejecting mutations with `-32601` (#1342) |
| Hosted Cloud Gate, zero-PAT labeler, & runner isolation | `github_app/reconciler.py` and `github_app/policy_parity.py` verify non-passing housekeeping run priority (#1330), `local-audit-request` parity, and zero-content-read policy projections (#1335, `tests/test_github_app.py`, `tests/test_github_app_policy_parity.py`); `templates/workflows/code-mower-agent-pr-labeler.yml.j2` and `upgrade.py` verify zero-PAT GitHub App fallback and REST label mutations (#1339, `tests/test_zero_pat_agent_labeler.py`); `provider_runners/process.py`, `claude_cli_environment.py`, `antigravity_cli_audit_pr.py`, `gemini_cli_audit_pr.py`, and `claude_audit_pr.py` verify ephemeral clean `HOME`/`TMPDIR` isolation, macOS Keychain `HOME` preservation, and `CLAUDE_CODE_SAFE_MODE=1` (#1336, #1343, `tests/test_ephemeral_runner_home.py`, `tests/test_provider_runners_process.py`) |
| Reviewer calibration, anti-ratchet, & replay costs | `codex_audit_pr.py`, `claude_audit_pr.py`, `templates/lane_prompts/base-audit.md`, `preflight.py`, `delta_audit.py`, `delta_prompt.py`, `replay.py`, `reviewer_spend.py`, `calibration_benchmark.py`, and `calibration_suite.py` verify Codex P2-vs-P3 and Claude recall-floor rubrics (#1334), Round-2 ratchet-churn detection (#1340), and Antigravity-scoped incomplete-context prompts plus 4-bucket `reviewer_usd` extraction (#1337, `tests/test_replay.py`, `tests/test_reviewer_spend.py`, `tests/test_calibration_benchmark.py`, `tests/test_calibration_suite.py`) |
| Release-event binding | Release-event runs derive the unique attempt-1 candidate run via paginated `scripts/release_candidate.py resolve-run` (verifying `total_count` completeness), paired with remote `refs/tags/v1.17.0` commit peel verification, with zero reliance on retired cross-release variables |
| Unchanged product boundary | Single-owner workflow separation, thin reusable gate and PR-ops callers, 2-stage branch protection bootstrap, `agent sync-rules`, `vendor_families.py`, delta fix-round audits, companion-bot scaffolding, GraphQL `timelineItems` override verification, calibration benchmark suite, opt-in `ubuntu-latest` cloud audit lane, Board, Graphify, Slack, lifecycle telemetry, cloud schemas, provider authority, GitHub App gate, runner fleet management, and privacy behavior remain compatible with v1.16.0 |
| Publish and reinstall | Retained `candidate.json` and `rehearsal.json` verification, `resolve-run` uniqueness checks, release-identity verification on `$RELEASE_SHA`, and explicit repository-owner approval precede tagging `v1.17.0`; completed no-publish verification precedes `publish_pypi=true`; completed PyPI publication, canonical PyPI digest parity, `CODE_MOWER_*_PUBLISH == false`, and re-verified candidate precede creating the GitHub Release; publication does not rebuild; `release`-event run verifies the same candidate with both publication jobs skipped; GitHub and PyPI assets match byte-for-byte; canonical reinstall matches release identity |

The candidate normally soaks for at least 24 hours and receives two independent
clean install or upgrade passes. A shortened soak is permitted only if #1332
records the reason, risk, exact independent evidence, and rollback plan before
publication.

Raw source, diffs, prompts, transcripts, provider output, credentials, local
paths, private graph data, Slack content, and Board/session state remain local.

Follow [the v1.17.0 runbook](v1170-release-runbook.md). Any source or packaged
document change after candidate creation invalidates the candidate. A failed,
missing, expired, rerun, or ambiguous candidate is a stop and does not authorize
a replacement build without newly reviewed release source.
