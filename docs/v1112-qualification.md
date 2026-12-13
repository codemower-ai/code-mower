# v1.11.2 qualification contract and evidence matrix

This document defines the immutable acceptance contract for #1266. Observed
results belong on #1266, the release pull request, and the GitHub Release. Do
not edit qualified source to insert later results or private data.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The release PR actual `mergeCommit.oid` after independent exact-head review, CI, and the authoritative gate |
| Candidate | First successful attempt of `Code Mower Immutable Candidate`, dispatched on `main` while `GITHUB_SHA` equals that merge SHA |
| Artifacts | Retained `code_mower-1.11.2-py3-none-any.whl`, `code_mower-1.11.2.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v1.11.2` tag, retained candidate run verified via `scripts/release_candidate.py resolve-run`, production publication run, non-publishing release-event run, and byte-identical GitHub assets |
| Installed release | Canonical PyPI download whose version and SHA-256 match the accepted candidate |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source | v1.11.1 (#1269, `cac9645cf38e272e58774c23288fbad577ea882b`) and #1267 (`d6db8ff58d39853c3bb4954d83c91fe499890ce1`, Ref #1264) are ancestors; release text is final; privacy, documentation lifecycle, package inventory, Python 3.12 through 3.14, wheel rehearsal, independent exact-head review, and gate pass |
| Fresh install | The exact wheel installs in a disposable Python 3.12 environment, reports `code-mower 1.11.2`, and creates no product state or service by default; optional extras (`acp`, `github-app`, `coworker`) stay outside base dependencies |
| Upgrade and rollback | A canonical v1.11.1 wheel (`6aaae464464ef680423f926a463f9d5ad645938c340a75d81ab307e1d0cca293`; sdist `89973c9595aa1d31fc60b905e7c3619ec14ab7f9dced15138bdb5296cb6d04bf`) upgrades to the exact candidate and can be restored in disposable state while preserving synthetic operator state |
| Self-update & runner management | Pre-publication offline installed-wheel rehearsal in a clean temp venv under scrubbed `env -i` with `PYTHONPATH` unset verifies the retained `code_mower-1.11.2-py3-none-any.whl` SHA-256 against `candidate.json`, installs only the retained wheel and its runtime dependencies offline from a pre-staged local wheelhouse to complete the base-install check (`code-mower 1.11.2`, `site-packages` import containment outside the checkout, CLI `--help`, and no test/optional extras), and then separately installs pre-staged `pytest` and its dependencies offline from the local wheelhouse (`--no-index --find-links`) before running exact-`$RELEASE_SHA` `git archive`-extracted `tests/test_self_update.py`, `tests/test_runners.py`, `tests/test_preflight.py`, `tests/test_codex_audit_pr.py`, and `tests/test_claude_audit_pr.py` (with shared helper `tests/lineage_consumer_fixtures.py` extracted alongside them) via `python -P -m pytest`; post-publication Section 7 runs on a clean host without pre-existing system-wide runner units under canonical-PyPI-only scrubbed pip isolation (`PIP_CONFIG_FILE=/dev/null`, `PIP_NO_CACHE_DIR=1`, `PIP_INDEX_URL=https://pypi.org/simple/`), verifies canonical wheel digest and installed package files/digests against the retained wheel in `candidate.json`, upgrades a disposable `v1.11.1` venv via explicit `runners upgrade --target 1.11.2` (`before_version == "1.11.1"`, `after_version == "1.11.2"`), exercises live automatic runner-venv upgrade via a disposable pip-owned virtualenv `1.11.2` CLI running `code-mower self-update --version 1.11.2` (without `--check` or `--skip-runner-venv`) on a second disposable `v1.11.1` runner venv, and confirms clean `runners status` and `self-update --version 1.11.2 --check` |
| Single-owner workflow separation, `builder:*` fallback matching, & lane-scoped dispatches | `code-mower-agent-pr-labeler.yml(.j2)` matches `branch_prefixes` first then case-insensitive existing `builder:*` PR labels (including aliases) on non-prefixed branches (`agy/*`, `feat/*`, `fix/*`) while honoring `merge_authority_excludes_author`, delegates stale terminal-label cleanup for `review_hygiene` lanes strictly to SHA-aware `clear-stale` (preserving legacy `synchronize`/`reopened` rearming for lanes without `clear-stale`), matches live labels case-insensitively (`grep -Fixq`), and skips Apply when no label additions or removals are planned; `review-clear-stale.yml(.j2)` triggers on `[synchronize, reopened]`; `local-audit-request.yml(.j2)` triggers on `[opened, reopened, synchronize, labeled]` with job-level per-lane concurrency; `clear_stale.py` and `local-audit-request.yml(.j2)` scope `code-mower-local-review` dispatches via optional `client_payload.lane` validated in `audit_publication.py prepare-review` (`requested_lane`) and honored in `self-hosted-local-audit.yml.j2` / `.github/workflows/local-cli-audit.yml`; and `clear_stale.main()` preserves fallback dispatch when the webhook event snapshot lacked `needs-*` or a custom dispatch event name is used while keeping `--dispatch-workflow` deduplicated (#1264, #1267, `tests/test_sync_race_1264.py`, `tests/test_clear_stale.py`, `tests/test_audit_publication.py`) |
| Zero-override `v1.6.1`/`v1.6.2`/`v1.8.0`/`v1.11.0`/`v1.11.1` workflow upgrades | `upgrade_workflow_baselines.json` and `upgrade.py` (`_match_prior_workflow_baseline` minimum-override selection and legacy prefix-only `agent_pr_rules_json` reconstruction) upgrade unmodified `v1.6.1`, `v1.6.2`, `v1.8.0`, `v1.11.0`, and `v1.11.1` repositories to `v1.11.2` with zero spurious `preserved_overrides` while retaining executable bits and custom repository overrides (#1264, #1267, `tests/test_sync_race_1264.py`, `tests/test_upgrade.py`, `tests/test_lineage_producer_artifacts.py`) |
| Release-event binding | Release-event runs derive the unique attempt-1 candidate run via paginated `scripts/release_candidate.py resolve-run` (verifying `total_count` completeness and remote tag peel) with zero reliance on retired cross-release variables |
| Unchanged product boundary | Standalone `tools/` P2 gate bridge, `CODE_MOWER_GATE_APP_SLUG` actor resolution, policy-aware `CODE_MOWER_P2_CAP_JSON`, delta fix-round audits, companion-bot scaffolding, GraphQL `timelineItems` override verification, Board, Graphify, Slack, lifecycle telemetry, cloud schemas, provider authority, GitHub App gate, thin reusable workflow profile, runner fleet management, and privacy behavior remain compatible with v1.11.1 |
| Publish and reinstall | Retained `candidate.json` and `rehearsal.json` verification, `resolve-run` uniqueness checks, exact-candidate cross-vendor audits, release-identity re-verification on `$RELEASE_SHA`, soak decision, and explicit repository-owner approval on #1266 precede tagging `v1.11.2`; completed no-publish verification precedes `publish_pypi=true`; completed PyPI publication, canonical PyPI digest parity, `CODE_MOWER_*_PUBLISH == false`, and re-verified candidate precede creating the GitHub Release; publication does not rebuild; `release`-event run verifies the same candidate with both publication jobs skipped; GitHub and PyPI assets match byte-for-byte; canonical reinstall matches release identity |

The candidate normally soaks for at least 24 hours and receives two independent
clean install or upgrade passes. A shortened soak is permitted only if #1266
records the reason, risk, exact independent evidence, and rollback plan before
publication.

Raw source, diffs, prompts, transcripts, provider output, credentials, local
paths, private graph data, Slack content, and Board/session state remain local.

Follow [the v1.11.2 runbook](v1112-release-runbook.md). Any source or packaged
document change after candidate creation invalidates the candidate. A failed,
missing, expired, rerun, or ambiguous candidate is a stop and does not authorize
a replacement build without newly reviewed release source.
