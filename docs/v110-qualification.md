# v1.10.0 qualification contract and evidence matrix

This document defines the immutable acceptance contract for #1248. Observed
results belong on #1248, the release pull request, and the GitHub Release. Do
not edit qualified source to insert later results or private data.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The release PR actual `mergeCommit.oid` after independent exact-head review, CI, and the authoritative gate |
| Candidate | First successful attempt of `Code Mower Immutable Candidate`, dispatched on `main` while `GITHUB_SHA` equals that merge SHA |
| Artifacts | Retained `code_mower-1.10.0-py3-none-any.whl`, `code_mower-1.10.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v1.10.0` tag, retained candidate run verified via `scripts/release_candidate.py resolve-run`, production publication run, non-publishing release-event run, and byte-identical GitHub assets |
| Installed release | Canonical PyPI download whose version and SHA-256 match the accepted candidate |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source | #1239, #1243, #1244, #1245, and #1246 are ancestors; release text is final; privacy, documentation lifecycle, package inventory, Python 3.12 through 3.14, wheel rehearsal, independent exact-head review, and gate pass |
| Fresh install | The exact wheel installs in a disposable Python 3.12 environment, reports `code-mower 1.10.0`, and creates no product state or service by default; optional extras (`acp`, `github-app`, `coworker`) stay outside base dependencies |
| Upgrade and rollback | A canonical v1.9.0 wheel upgrades to the exact candidate and can be restored in disposable state while preserving synthetic operator state |
| Self-update & runner management | Pre-publication offline installed-wheel rehearsal in a clean temp venv under scrubbed `env -i` with `PYTHONPATH` unset verifies the retained `code_mower-1.10.0-py3-none-any.whl` SHA-256 against `candidate.json`, installs only the retained wheel and its runtime dependencies offline from a pre-staged local wheelhouse to complete the base-install check (`code-mower 1.10.0`, `site-packages` import containment outside the checkout, CLI `--help`, and no test/optional extras), and then separately installs pre-staged `pytest` and its dependencies offline from the local wheelhouse (`--no-index --find-links`) before running exact-`$RELEASE_SHA` `git archive`-extracted `tests/test_self_update.py`, `tests/test_runners.py`, `tests/test_preflight.py`, `tests/test_codex_audit_pr.py`, and `tests/test_claude_audit_pr.py` via `python -P -m pytest`; post-publication Section 7 runs on a clean host without pre-existing system-wide runner units under canonical-PyPI-only scrubbed pip isolation (`PIP_CONFIG_FILE=/dev/null`, `PIP_NO_CACHE_DIR=1`, `PIP_INDEX_URL=https://pypi.org/simple/`), verifies canonical wheel digest and installed package files/digests against the retained wheel in `candidate.json`, upgrades a disposable `v1.9.0` venv via explicit `runners upgrade --target 1.10.0` (`before_version == "1.9.0"`, `after_version == "1.10.0"`), exercises live automatic runner-venv upgrade via a disposable pip-owned virtualenv `1.10.0` CLI running `code-mower self-update --version 1.10.0` (without `--check` or `--skip-runner-venv`) on a second disposable `v1.9.0` runner venv, and confirms clean `runners status` and `self-update --version 1.10.0 --check` |
| Thin reusable workflow profile | `code-mower init --profile thin` (`templates/workflows/code-mower-thin.yml.j2`, `docs/thin-onboarding.md`, #1246) passes `tests/test_thin_profile.py` (3-file output, existing-config preservation, custom secret/author preservation, `.yml`/`.yaml` gate coexistence and policy-profile parity guards, thin `upgrade --pin`, and thin-aware `lane_status` rerun commands) and installed-wheel CLI smoke checks |
| Configurable `audit.blocker_severities` | `audit.blocker_severities` with mandatory `P0`/`P1` floor (#1245) passes `tests/test_config.py`, `tests/test_policy_profiles.py`, `tests/test_preflight.py`, `tests/test_codex_audit_pr.py`, and `tests/test_claude_audit_pr.py` (rejecting `P3` blockers, escalating critical paths under advisory `P2`, and failing closed on unreadable trusted blocker policy) |
| Companion bot templates | Official Devin Bot and Grok Bot companion templates (`integrations/devin-bot/`, `integrations/grok-bot/`, #1243) pass `tests/test_companion_bots.py` covering separation of duties, head-SHA-bound `audit-findings` wakeups, post-commit preflight ordering, and privacy hygiene |
| Pin-only upgrade & YAML parsing speedup | `code-mower upgrade --pin-only` (#1239) and PyYAML `CSafeLoader`/`CBaseLoader` + LRU caching optimization (#1244) pass `tests/test_upgrade.py` and `tests/test_init_actionlint.py` (standalone pin shell validation, customized `AGENT_RULES.md` preservation, read-only custom workflows, and synced `tools/workflow_actionlint.py`) |
| Release-event binding | Release-event runs derive the unique attempt-1 candidate run via paginated `scripts/release_candidate.py resolve-run` (verifying `total_count` completeness and remote tag peel) with zero reliance on retired cross-release variables |
| Unchanged product boundary | Board, Graphify, Slack, lifecycle telemetry, cloud schemas, provider authority, GitHub App gate, runner fleet management, and privacy behavior remain compatible with v1.9.0 |
| Publish and reinstall | Retained `candidate.json` and `rehearsal.json` verification, `resolve-run` uniqueness checks, exact-candidate cross-vendor audits, release-identity re-verification on `$RELEASE_SHA`, soak decision, and explicit repository-owner approval on #1248 precede tagging `v1.10.0`; completed no-publish verification precedes `publish_pypi=true`; completed PyPI publication, canonical PyPI digest parity, `CODE_MOWER_*_PUBLISH == false`, and re-verified candidate precede creating the GitHub Release; publication does not rebuild; `release`-event run verifies the same candidate with both publication jobs skipped; GitHub and PyPI assets match byte-for-byte; canonical reinstall matches release identity |

The candidate normally soaks for at least 24 hours and receives two independent
clean install or upgrade passes. A shortened soak is permitted only if #1248
records the reason, risk, exact independent evidence, and rollback plan before
publication.

Raw source, diffs, prompts, transcripts, provider output, credentials, local
paths, private graph data, Slack content, and Board/session state remain local.

Follow [the v1.10.0 runbook](v110-release-runbook.md). Any source or packaged
document change after candidate creation invalidates the candidate. A failed,
missing, expired, rerun, or ambiguous candidate is a stop and does not authorize
a replacement build without newly reviewed release source.
