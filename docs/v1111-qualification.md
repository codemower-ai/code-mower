# v1.11.1 qualification contract and evidence matrix

This document defines the immutable acceptance contract for #1263. Observed
results belong on #1263, the release pull request, and the GitHub Release. Do
not edit qualified source to insert later results or private data.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The release PR actual `mergeCommit.oid` after independent exact-head review, CI, and the authoritative gate |
| Candidate | First successful attempt of `Code Mower Immutable Candidate`, dispatched on `main` while `GITHUB_SHA` equals that merge SHA |
| Artifacts | Retained `code_mower-1.11.1-py3-none-any.whl`, `code_mower-1.11.1.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v1.11.1` tag, retained candidate run verified via `scripts/release_candidate.py resolve-run`, production publication run, non-publishing release-event run, and byte-identical GitHub assets |
| Installed release | Canonical PyPI download whose version and SHA-256 match the accepted candidate |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source | v1.11.0 (#1262, `0479664bfeb8526afa33a5683e57b9a733fd396b`) and #1265 (`dc1a868818428425e5c3e471502c15ef9a0442b7`, Ref #1252) are ancestors; release text is final; privacy, documentation lifecycle, package inventory, Python 3.12 through 3.14, wheel rehearsal, independent exact-head review, and gate pass |
| Fresh install | The exact wheel installs in a disposable Python 3.12 environment, reports `code-mower 1.11.1`, and creates no product state or service by default; optional extras (`acp`, `github-app`, `coworker`) stay outside base dependencies |
| Upgrade and rollback | A canonical v1.11.0 wheel (`c1df3d807b7884e46f8df4b37bf790d0eaaac57ed8de55143f34545f01055584`; sdist `79332c9f2e4656beb1ea2bedd29a4419c4a485d83ebabb30ad7f92ea14fc01e0`) upgrades to the exact candidate and can be restored in disposable state while preserving synthetic operator state |
| Self-update & runner management | Pre-publication offline installed-wheel rehearsal in a clean temp venv under scrubbed `env -i` with `PYTHONPATH` unset verifies the retained `code_mower-1.11.1-py3-none-any.whl` SHA-256 against `candidate.json`, installs only the retained wheel and its runtime dependencies offline from a pre-staged local wheelhouse to complete the base-install check (`code-mower 1.11.1`, `site-packages` import containment outside the checkout, CLI `--help`, and no test/optional extras), and then separately installs pre-staged `pytest` and its dependencies offline from the local wheelhouse (`--no-index --find-links`) before running exact-`$RELEASE_SHA` `git archive`-extracted `tests/test_self_update.py`, `tests/test_runners.py`, `tests/test_preflight.py`, `tests/test_codex_audit_pr.py`, and `tests/test_claude_audit_pr.py` via `python -P -m pytest`; post-publication Section 7 runs on a clean host without pre-existing system-wide runner units under canonical-PyPI-only scrubbed pip isolation (`PIP_CONFIG_FILE=/dev/null`, `PIP_NO_CACHE_DIR=1`, `PIP_INDEX_URL=https://pypi.org/simple/`), verifies canonical wheel digest and installed package files/digests against the retained wheel in `candidate.json`, upgrades a disposable `v1.11.0` venv via explicit `runners upgrade --target 1.11.1` (`before_version == "1.11.0"`, `after_version == "1.11.1"`), exercises live automatic runner-venv upgrade via a disposable pip-owned virtualenv `1.11.1` CLI running `code-mower self-update --version 1.11.1` (without `--check` or `--skip-runner-venv`) on a second disposable `v1.11.0` runner venv, and confirms clean `runners status` and `self-update --version 1.11.1 --check` |
| Standalone `p2_gate_bridge.py`, App actor, & policy-aware P2 cap | Real `apply_init_plan` standalone `tools/` bundle (`tools/decisions.py`, `tools/audit_labeler_lib.py`, `tools/p2_gate_bridge.py`) imports cleanly under isolated `python -I` without stubs or `src/` on `PYTHONPATH`, `CODE_MOWER_GATE_APP_SLUG` resolves `<app-slug>[bot]` directly for GitHub App installation tokens without failing GraphQL `viewer`, and `config.py`/`init.py`/`upgrade.py` resolve effective blocker severities (`audit.blocker_severities` + `audit.policy_profile`) to auto-disable `CODE_MOWER_P2_CAP_JSON` and toggle default `checks: read` when `P2` is non-blocking (#1265, `tests/test_p2_gate_wiring.py`) |
| P2 CI verification, anti-gaming, & upgrade permissions | `_gh_check_ci_passed` and `_discover_pr_ci_workflows` exclude auxiliary non-CI Code Mower workflows and require at least one non-skipped `conclusion == "success"` `github-actions` check run per required CI suite, `_parse_audit_comment_findings` fails closed on truncated or incomplete `PASS` comments, `p2_cap.py` blocks false `round_reduction` credit for relocated finding IDs/titles via an order-independent withheld pool, and `code-mower upgrade` preserves executable (`0o755`) bits on `tools/lanes/lineage-producer.sh` with `v1.11.0` baseline coverage (#1265, `tests/test_p2_cap.py`, `tests/test_p2_graduation.py`, `tests/test_p2_gate_wiring.py`, `tests/test_upgrade.py`, `tests/test_thin_profile.py`) |
| Release-event binding | Release-event runs derive the unique attempt-1 candidate run via paginated `scripts/release_candidate.py resolve-run` (verifying `total_count` completeness and remote tag peel) with zero reliance on retired cross-release variables |
| Unchanged product boundary | Delta fix-round audits, companion-bot scaffolding, GraphQL `timelineItems` override verification, Board, Graphify, Slack, lifecycle telemetry, cloud schemas, provider authority, GitHub App gate, thin reusable workflow profile, runner fleet management, and privacy behavior remain compatible with v1.11.0 |
| Publish and reinstall | Retained `candidate.json` and `rehearsal.json` verification, `resolve-run` uniqueness checks, exact-candidate cross-vendor audits, release-identity re-verification on `$RELEASE_SHA`, soak decision, and explicit repository-owner approval on #1263 precede tagging `v1.11.1`; completed no-publish verification precedes `publish_pypi=true`; completed PyPI publication, canonical PyPI digest parity, `CODE_MOWER_*_PUBLISH == false`, and re-verified candidate precede creating the GitHub Release; publication does not rebuild; `release`-event run verifies the same candidate with both publication jobs skipped; GitHub and PyPI assets match byte-for-byte; canonical reinstall matches release identity |

The candidate normally soaks for at least 24 hours and receives two independent
clean install or upgrade passes. A shortened soak is permitted only if #1263
records the reason, risk, exact independent evidence, and rollback plan before
publication.

Raw source, diffs, prompts, transcripts, provider output, credentials, local
paths, private graph data, Slack content, and Board/session state remain local.

Follow [the v1.11.1 runbook](v1111-release-runbook.md). Any source or packaged
document change after candidate creation invalidates the candidate. A failed,
missing, expired, rerun, or ambiguous candidate is a stop and does not authorize
a replacement build without newly reviewed release source.
