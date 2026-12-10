# v1.8.0 qualification contract and evidence matrix

This document defines the immutable acceptance contract for #1218. Observed
results belong on #1218, the release pull request, and the GitHub Release. Do
not edit qualified source to insert later results or private data.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The release PR actual `mergeCommit.oid` after independent exact-head review, CI, and the authoritative gate |
| Candidate | First successful attempt of `Code Mower Immutable Candidate`, dispatched on `main` while `GITHUB_SHA` equals that merge SHA |
| Artifacts | Retained `code_mower-1.8.0-py3-none-any.whl`, `code_mower-1.8.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v1.8.0` tag, retained candidate run verified via `scripts/release_candidate.py resolve-run`, production publication run, non-publishing release-event run, and byte-identical GitHub assets |
| Installed release | Canonical PyPI download whose version and SHA-256 match the accepted candidate |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source | #1196–#1205, #1209, and #1213–#1217 are ancestors; release text is final; privacy, documentation lifecycle, package inventory, Python 3.12 through 3.14, wheel rehearsal, independent exact-head review, and gate pass |
| Fresh install | The exact wheel installs in a disposable Python 3.12 environment, reports `code-mower 1.8.0`, and creates no product state or service by default; optional extras (`acp`, `github-app`, `coworker`) stay outside base dependencies |
| Upgrade and rollback | A canonical v1.7.0 wheel upgrades to the exact candidate and can be restored in disposable state while preserving synthetic operator state |
| Trailer exclusion & upgrade CLI | PR-side `CODE_MOWER_BUILDER:<vendor>` commit-trailer author exclusion (#1209) and single-command `code-mower upgrade` with baseline matching and fail-closed structural diffing (#1213) pass unit, pure-stdlib, and packaging checks |
| Canonical rules & reusable gate | Canonical `.code-mower/AGENT_RULES.md` generation and thin reusable `workflow_call` gate (`.github/workflows/code-mower-gate-reusable.yml`) (#1215) pass unit, `actionlint`, and Board compatibility checks |
| Delta re-auditing & policy profiles | Live `--delta-context` stateful delta re-auditing, convergence telemetry, and `solo`/`team`/`regulated` path-aware policy profiles (#1196, #1198, #1199, #1216) pass regression suites |
| Execution sandbox | Pre-baked read-only execution-capable audit sandbox (`execution_sandbox.py`, #1217) passes containment, packaging, and read-only workspace checks |
| Local replay & calibration | `code-mower replay --last N` (#1214) and offline cross-vendor calibration benchmark engine (#1203) pass unit and privacy checks without exposing raw diffs or transcripts |
| Durable operator, ACP registry & PR budget | Durable SQLite operator store, fenced idempotency ledger, observe-only `ShadowOperator`, pinned ACP registry cache/drift detection, and advisory PR-size `doctor` guardrails (#1197, #1200–#1202, #1205) pass unit and privacy checks |
| Release-event binding | Release-event runs derive the unique attempt-1 candidate run via paginated `scripts/release_candidate.py resolve-run` (verifying `total_count` completeness and remote tag peel) with zero reliance on retired cross-release variables |
| Unchanged product boundary | Board, Graphify, Slack, lifecycle telemetry, cloud schemas, provider authority, GitHub App gate, and privacy behavior remain compatible with v1.7.0 |
| Publish and reinstall | No-publish verification consumes the retained candidate; publication does not rebuild; GitHub and PyPI assets match byte-for-byte; release-event publication jobs remain disabled; canonical reinstall matches release identity |

The candidate normally soaks for at least 24 hours and receives two independent
clean install or upgrade passes. A shortened soak is permitted only if #1218
records the reason, risk, exact independent evidence, and rollback plan before
publication.

Raw source, diffs, prompts, transcripts, provider output, credentials, local
paths, private graph data, Slack content, and Board/session state remain local.

Follow [the v1.8.0 runbook](v180-release-runbook.md). Any source or packaged
document change after candidate creation invalidates the candidate. A failed,
missing, expired, rerun, or ambiguous candidate is a stop and does not authorize
a replacement build without newly reviewed release source.
