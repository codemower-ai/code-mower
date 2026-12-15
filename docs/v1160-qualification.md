# v1.16.0 qualification contract and evidence matrix

This document defines the immutable acceptance contract for #1323 (`v1.16.0`).
Observed results belong on #1323, the release pull request, and the GitHub
Release. Do not edit qualified source to insert later results or private data.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The release PR actual `mergeCommit.oid` after independent exact-head review, CI, and the authoritative gate |
| Candidate | First successful attempt of `Code Mower Immutable Candidate`, dispatched on `main` while `GITHUB_SHA` equals that merge SHA |
| Artifacts | Retained `code_mower-1.16.0-py3-none-any.whl`, `code_mower-1.16.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v1.16.0` tag, retained candidate run verified via `scripts/release_candidate.py resolve-run`, production publication run, non-publishing release-event run, and byte-identical GitHub assets |
| Installed release | Canonical PyPI download whose version and SHA-256 match the accepted candidate |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source | v1.15.0 (#1320, `cb9fcca2a46fb0bfbd955da4e340dd5e70bce7cb`), #1324 (`e02e8c823feca81caed84802a0c06b56a5848fb4`), #1327 (`6ea7bf224eff4d0ad54c7f1c2b2d96889dbe5864`), #1326 (`e1126267b05e30f347c7ef4f454dde3b8ce6ed41`, Closes #1322), #1325 (`a94a158a2d70cf6671b3cf4420da8d6607be061a`), and #1328 (`1443996fc8d3bb7ba3cb3c2231df5973a8b9aef7`, Closes #1321) are ancestors; release text is final; privacy, documentation lifecycle, package inventory, Python 3.12 through 3.14, wheel rehearsal, independent exact-head review, and gate pass |
| Fresh install | The exact wheel installs in a disposable Python 3.12 environment, reports `code-mower 1.16.0`, and creates no product state or service by default; optional extras (`acp`, `github-app`, `coworker`) stay outside base dependencies |
| Upgrade and rollback | A canonical v1.15.0 wheel (`ef5c653828a4ab6e5472d8da0e34fa523f5d64f1da9c2532366ab37a15e5388b`; sdist `267bdb20793aa9d919109f88868a4afe31add3ec809ff2e355e9e585abfe5656`) upgrades to the exact candidate and can be restored in disposable state while preserving synthetic operator state |
| 2-stage branch protection, fleet DX, & offline wheel rehearsal | Pre-publication offline installed-wheel rehearsal verifies retained `code_mower-1.16.0-py3-none-any.whl` SHA-256 against `candidate.json`, runs base-install checks (`code-mower 1.16.0`, `site-packages` import containment, CLI `--help`), and runs exact-`$RELEASE_SHA` `tests/test_self_update.py`, `tests/test_runners.py`, `tests/test_doctor_fleet.py`, `tests/test_doctor.py`, `tests/test_doctor_github_checks.py`, and `tests/test_preflight.py` (with `tests/lineage_consumer_fixtures.py`), while checkout-backed exact-`$RELEASE_SHA` worktree verification covers `tests/test_config.py`; `doctor_checks/github_branch.py` implements 2-stage `--fix-branch-protection --branch-protection-stage auto|ci|gate --dry-run` (#1326, Closes #1322), `runners.py` implements sibling env sync and SSH `PATH` fallback, `self_update.py` preserves `pipx` `--backend`, and `doctor_fleet.py` parses `release-facts.generated.js` and audits fleet branch protection (#1325, #1326) |
| Hosted Cloud Gate parity & async webhook ack | `github_app/dispatcher.py`, `github_app/reconciler.py`, `github_app/policy_parity.py`, `github_app/auth.py`, and `github_app/cli.py` verify thin reusable caller regex parity, `pull_request_target` empty `pull_requests: []` verification, personal solo-owner parity, and bounded async webhook queue (`HTTP 202`) with structured NDJSON logging (#1327, `tests/test_github_app.py`, `tests/test_github_app_policy_parity.py`) |
| Gate & P2 edge-case hardening | `audit_labeler_lib.py`, `p2_gate_bridge.py`, `templates/workflows/code-mower-gate.yml.j2`, and `templates/upgrade_workflow_baselines.json` verify source-run base-change cutoff, replacement audit control-comment preservation, live base force-push check-in scopes, and shellcheck 64KB compliance (#1328, Closes #1321, `tests/test_p2_gate_wiring.py`) |
| Release-event binding | Release-event runs derive the unique attempt-1 candidate run via paginated `scripts/release_candidate.py resolve-run` (verifying `total_count` completeness), paired with remote `refs/tags/v1.16.0` commit peel verification, with zero reliance on retired cross-release variables |
| Unchanged product boundary | Single-owner workflow separation, thin reusable gate and PR-ops callers, `agent sync-rules`, `vendor_families.py`, delta fix-round audits, companion-bot scaffolding, GraphQL `timelineItems` override verification, calibration benchmark suite, opt-in `ubuntu-latest` cloud audit lane, Board, Graphify, Slack, lifecycle telemetry, cloud schemas, provider authority, GitHub App gate, runner fleet management, and privacy behavior remain compatible with v1.15.0 |
| Publish and reinstall | Retained `candidate.json` and `rehearsal.json` verification, `resolve-run` uniqueness checks, release-identity verification on `$RELEASE_SHA`, and explicit repository-owner approval precede tagging `v1.16.0`; completed no-publish verification precedes `publish_pypi=true`; completed PyPI publication, canonical PyPI digest parity, `CODE_MOWER_*_PUBLISH == false`, and re-verified candidate precede creating the GitHub Release; publication does not rebuild; `release`-event run verifies the same candidate with both publication jobs skipped; GitHub and PyPI assets match byte-for-byte; canonical reinstall matches release identity |

The candidate normally soaks for at least 24 hours and receives two independent
clean install or upgrade passes. A shortened soak is permitted only if #1323
records the reason, risk, exact independent evidence, and rollback plan before
publication.

Raw source, diffs, prompts, transcripts, provider output, credentials, local
paths, private graph data, Slack content, and Board/session state remain local.

Follow [the v1.16.0 runbook](v1160-release-runbook.md). Any source or packaged
document change after candidate creation invalidates the candidate. A failed,
missing, expired, rerun, or ambiguous candidate is a stop and does not authorize
a replacement build without newly reviewed release source.
