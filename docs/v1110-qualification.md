# v1.11.0 qualification contract and evidence matrix

This document defines the immutable acceptance contract for #1261. Observed
results belong on #1261, the release pull request, and the GitHub Release. Do
not edit qualified source to insert later results or private data.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The release PR actual `mergeCommit.oid` after independent exact-head review, CI, and the authoritative gate |
| Candidate | First successful attempt of `Code Mower Immutable Candidate`, dispatched on `main` while `GITHUB_SHA` equals that merge SHA |
| Artifacts | Retained `code_mower-1.11.0-py3-none-any.whl`, `code_mower-1.11.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v1.11.0` tag, retained candidate run verified via `scripts/release_candidate.py resolve-run`, production publication run, non-publishing release-event run, and byte-identical GitHub assets |
| Installed release | Canonical PyPI download whose version and SHA-256 match the accepted candidate |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source | #1253, #1254, #1255, #1256, #1257, #1258, #1259, and #1260 are ancestors; release text is final; privacy, documentation lifecycle, package inventory, Python 3.12 through 3.14, wheel rehearsal, independent exact-head review, and gate pass |
| Fresh install | The exact wheel installs in a disposable Python 3.12 environment, reports `code-mower 1.11.0`, and creates no product state or service by default; optional extras (`acp`, `github-app`, `coworker`) stay outside base dependencies |
| Upgrade and rollback | A canonical v1.10.0 wheel upgrades to the exact candidate and can be restored in disposable state while preserving synthetic operator state |
| Self-update & runner management | Pre-publication offline installed-wheel rehearsal in a clean temp venv under scrubbed `env -i` with `PYTHONPATH` unset verifies the retained `code_mower-1.11.0-py3-none-any.whl` SHA-256 against `candidate.json`, installs only the retained wheel and its runtime dependencies offline from a pre-staged local wheelhouse to complete the base-install check (`code-mower 1.11.0`, `site-packages` import containment outside the checkout, CLI `--help`, and no test/optional extras), and then separately installs pre-staged `pytest` and its dependencies offline from the local wheelhouse (`--no-index --find-links`) before running exact-`$RELEASE_SHA` `git archive`-extracted `tests/test_self_update.py`, `tests/test_runners.py`, `tests/test_preflight.py`, `tests/test_codex_audit_pr.py`, and `tests/test_claude_audit_pr.py` via `python -P -m pytest`; post-publication Section 7 runs on a clean host without pre-existing system-wide runner units under canonical-PyPI-only scrubbed pip isolation (`PIP_CONFIG_FILE=/dev/null`, `PIP_NO_CACHE_DIR=1`, `PIP_INDEX_URL=https://pypi.org/simple/`), verifies canonical wheel digest and installed package files/digests against the retained wheel in `candidate.json`, upgrades a disposable `v1.10.0` venv via explicit `runners upgrade --target 1.11.0` (`before_version == "1.10.0"`, `after_version == "1.11.0"`), exercises live automatic runner-venv upgrade via a disposable pip-owned virtualenv `1.11.0` CLI running `code-mower self-update --version 1.11.0` (without `--check` or `--skip-runner-venv`) on a second disposable `v1.10.0` runner venv, and confirms clean `runners status` and `self-update --version 1.11.0 --check` |
| Delta-only fix-round audits | Immutable `CODE_MOWER_DELTA_ENVELOPE` eligibility (`delta_envelope.py`, #1253), delta-scoped reviewer prompt and hardened git delta inspector (`delta_prompt.py`, #1257), and live Codex/Claude delta wiring with cryptographic `blocker_details_sha256` archive verification (`codex_audit_pr.py`, `claude_audit_pr.py`, `audit_publication.py`, #1259) pass `tests/test_delta_envelope.py`, `tests/test_delta_prompt.py`, and `tests/test_delta_live_wiring.py` |
| Bounded `audit.p2_round_limit` & live gate graduation | `audit.p2_round_limit` config and anti-gaming evaluator (`p2_cap.py`, #1254), autonomous graduation executor and idempotent follow-up issue writer (`p2_graduation.py`, #1258), and standalone/reusable live gate wiring (`p2_gate_bridge.py`, #1260) pass `tests/test_p2_cap.py`, `tests/test_p2_graduation.py`, and `tests/test_p2_gate_wiring.py` (enforcing the mandatory `P0`/`P1`/CI safety floor, per-subset historical minimums across renames and skipped heads, PR-bound CI verification, and standalone `tools/` execution) |
| Companion bot scaffolder | `code-mower companion init` for Devin Bot and Grok Bot (`companion.py`, #1256) passes `tests/test_companion_init.py` and `tests/test_companion_bots.py` covering canonical `integrations/` template rendering, `github.com` remote detection, `--check` drift detection, symlink/path containment, and installed-wheel CLI smoke checks |
| GraphQL `timelineItems` override fix & v1.10.0 polish | Unified reverse-paginated GraphQL `timelineItems` `gate:override` verification, competing gate-workflow `doctor` checks, confirmed remote-absence `lane_status` handling, and native `codex exec review` submodule-ignore overrides (#1255) pass `tests/test_gate_timeline_graphql.py`, `tests/test_thin_profile.py`, and `tests/test_codex_audit_pr.py` |
| Release-event binding | Release-event runs derive the unique attempt-1 candidate run via paginated `scripts/release_candidate.py resolve-run` (verifying `total_count` completeness and remote tag peel) with zero reliance on retired cross-release variables |
| Unchanged product boundary | Board, Graphify, Slack, lifecycle telemetry, cloud schemas, provider authority, GitHub App gate, thin reusable workflow profile, runner fleet management, and privacy behavior remain compatible with v1.10.0 |
| Publish and reinstall | Retained `candidate.json` and `rehearsal.json` verification, `resolve-run` uniqueness checks, exact-candidate cross-vendor audits, release-identity re-verification on `$RELEASE_SHA`, soak decision, and explicit repository-owner approval on #1261 precede tagging `v1.11.0`; completed no-publish verification precedes `publish_pypi=true`; completed PyPI publication, canonical PyPI digest parity, `CODE_MOWER_*_PUBLISH == false`, and re-verified candidate precede creating the GitHub Release; publication does not rebuild; `release`-event run verifies the same candidate with both publication jobs skipped; GitHub and PyPI assets match byte-for-byte; canonical reinstall matches release identity |

The candidate normally soaks for at least 24 hours and receives two independent
clean install or upgrade passes. A shortened soak is permitted only if #1261
records the reason, risk, exact independent evidence, and rollback plan before
publication.

Raw source, diffs, prompts, transcripts, provider output, credentials, local
paths, private graph data, Slack content, and Board/session state remain local.

Follow [the v1.11.0 runbook](v1110-release-runbook.md). Any source or packaged
document change after candidate creation invalidates the candidate. A failed,
missing, expired, rerun, or ambiguous candidate is a stop and does not authorize
a replacement build without newly reviewed release source.
