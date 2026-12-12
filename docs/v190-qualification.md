# v1.9.0 qualification contract and evidence matrix

This document defines the immutable acceptance contract for #1241. Observed
results belong on #1241, the release pull request, and the GitHub Release. Do
not edit qualified source to insert later results or private data.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The release PR actual `mergeCommit.oid` after independent exact-head review, CI, and the authoritative gate |
| Candidate | First successful attempt of `Code Mower Immutable Candidate`, dispatched on `main` while `GITHUB_SHA` equals that merge SHA |
| Artifacts | Retained `code_mower-1.9.0-py3-none-any.whl`, `code_mower-1.9.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v1.9.0` tag, retained candidate run verified via `scripts/release_candidate.py resolve-run`, production publication run, non-publishing release-event run, and byte-identical GitHub assets |
| Installed release | Canonical PyPI download whose version and SHA-256 match the accepted candidate |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source | #1221, #1222, #1226, #1227, #1233, #1234, and #1240 are ancestors; release text is final; privacy, documentation lifecycle, package inventory, Python 3.12 through 3.14, wheel rehearsal, independent exact-head review, and gate pass |
| Fresh install | The exact wheel installs in a disposable Python 3.12 environment, reports `code-mower 1.9.0`, and creates no product state or service by default; optional extras (`acp`, `github-app`, `coworker`) stay outside base dependencies |
| Upgrade and rollback | A canonical v1.8.0 wheel upgrades to the exact candidate and can be restored in disposable state while preserving synthetic operator state |
| Self-update & runner management | Pre-publication installed-wheel rehearsal verifies `$CANDIDATE_DIR` via `scripts/release_candidate.py verify --require-candidate` and `verify_rehearsal`, asserts the retained `code_mower-1.9.0-py3-none-any.whl` SHA-256 matches `candidate.json`, stages dependency wheels into a local wheelhouse, installs the retained wheel offline (`PIP_NO_INDEX=1 --no-index --find-links`) into a clean temp venv under scrubbed `env -i` with `python -I`, verifies its `site-packages` import path outside the repo checkout (`code-mower --version`, `self-update --help`, `runners --help`), and runs `python -I -m pytest` on `tests/test_self_update.py` and `tests/test_runners.py` extracted via `git archive "$RELEASE_SHA"` covering `code-mower self-update` (`self_update.py`, #1221, #1240) and `code-mower runners status/upgrade/add` (`runners.py`, #1240); post-publication Section 7 runs on a clean host with no pre-existing `/etc/systemd/system` runner units under scrubbed `env -i` and `python -I`, seeds a disposable `--venv-path` with digest-verified `v1.8.0` (`previous_wheel_sha256`), upgrades it via the reinstalled `1.9.0` CLI (`runners upgrade --target 1.9.0`, asserting `before_version == "1.8.0"` and `after_version == "1.9.0"`), asserts `runners status --json` (`ok`, `healthy`, `venv_exists`, `venv_version == "1.9.0"`, `version_drift is False`, `issues == []`, `runners == []`), and asserts `self-update --version 1.9.0 --check --skip-runner-venv --json` against canonical PyPI |
| Agent setup & preflight auto-detect | `code-mower agent setup` / `agent status` (`agent_setup.py`, #1222) and `preflight` builder auto-detect plus single-pass exhaustive finding reporting (#1233) pass offline unit and packaging checks |
| Private-repo findings & CLI inspection | Opted-in sanitized private-repo findings with temp-worktree path normalization (#1226) and `code-mower audit-findings` (`audit_findings.py`, #1227) pass privacy, redaction, and CLI regression suites without leaking raw diffs or local paths |
| Governance & trailer hardening | `clear_stale` author-exclusion enforcement and blank-line `Co-Authored-By:` trailer resilience (#1233) pass lineage, workflow, and gate regression suites |
| Adoption doctor hardening | GitHub-App-aware `doctor --adoption` (`app_id=15368` deadlock detection, `--fix-branch-protection`, owner-in-`*_BOT_AUTHORS` guard, unrequired `DISPATCH_TOKEN` suppression, #1234) passes offline unit and pure-stdlib checks |
| Release-event binding | Release-event runs derive the unique attempt-1 candidate run via paginated `scripts/release_candidate.py resolve-run` (verifying `total_count` completeness and remote tag peel) with zero reliance on retired cross-release variables |
| Unchanged product boundary | Board, Graphify, Slack, lifecycle telemetry, cloud schemas, provider authority, GitHub App gate, and privacy behavior remain compatible with v1.8.0 |
| Publish and reinstall | Retained `candidate.json` and `rehearsal.json` verification (`release_candidate.py verify --require-candidate` + `verify_rehearsal`), `resolve-run` uniqueness checks, exact-candidate cross-vendor audits, release-identity re-verification on `$RELEASE_SHA`, soak decision, and explicit repository-owner approval on #1241 precede tagging `v1.9.0`; completed no-publish verification (`VERIFY_RUN_ID`) precedes `publish_pypi=true`; completed PyPI publication (`PUBLISH_RUN_ID`), canonical PyPI JSON digest parity, `CODE_MOWER_*_PUBLISH == false`, and re-verified `$CANDIDATE_DIR` precede creating the GitHub Release; publication does not rebuild; release-event run (`RELEASE_EVENT_RUN_ID`) verifies the same candidate with both publication jobs skipped; GitHub and PyPI assets match byte-for-byte; canonical reinstall matches release identity |

The candidate normally soaks for at least 24 hours and receives two independent
clean install or upgrade passes. A shortened soak is permitted only if #1241
records the reason, risk, exact independent evidence, and rollback plan before
publication.

Raw source, diffs, prompts, transcripts, provider output, credentials, local
paths, private graph data, Slack content, and Board/session state remain local.

Follow [the v1.9.0 runbook](v190-release-runbook.md). Any source or packaged
document change after candidate creation invalidates the candidate. A failed,
missing, expired, rerun, or ambiguous candidate is a stop and does not authorize
a replacement build without newly reviewed release source.
