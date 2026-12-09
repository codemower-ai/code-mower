# v1.7.0 qualification contract and evidence matrix

This document defines the immutable acceptance contract for #1194. Observed
results belong on #1194, the release pull request, and the GitHub Release. Do
not edit qualified source to insert later results or private data.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The release PR actual `mergeCommit.oid` after independent exact-head review, CI, and the authoritative gate |
| Candidate | First successful attempt of `Code Mower Immutable Candidate`, dispatched on `main` while `GITHUB_SHA` equals that merge SHA |
| Artifacts | Retained `code_mower-1.7.0-py3-none-any.whl`, `code_mower-1.7.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v1.7.0` tag, retained candidate run verified via `scripts/release_candidate.py resolve-run`, production publication run, non-publishing release-event run, and byte-identical GitHub assets |
| Installed release | Canonical PyPI download whose version and SHA-256 match the accepted candidate |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source | #1161–#1166, #1168–#1171, #1180–#1187, #1189, and #1191–#1193 are ancestors; release text is final; privacy, documentation lifecycle, package inventory, Python 3.12 through 3.14, wheel rehearsal, independent exact-head review, and gate pass |
| Fresh install | The exact wheel installs in a disposable Python 3.12 environment, reports `code-mower 1.7.0`, and creates no product state or service by default; optional extras (`acp`, `github-app`, `coworker`) stay outside base dependencies |
| Upgrade and rollback | A canonical v1.6.2 wheel upgrades to the exact candidate and can be restored in disposable state while preserving synthetic operator state |
| GitHub App & DB-free gate | GitHub App JWT/token handling, DB-free webhook and polling reconciliation, optional SHA-pinned App token workflow fallback keeping keys off self-hosted audit runners, and quiet label-write + newest-first attestation short-circuiting pass unit and `actionlint` checks |
| Linux container runtime | Non-root `docker/runtime.Dockerfile`, Compose pilot manifests, secret-file entrypoint hydration, and `code-mower doctor --container` diagnostics pass contract and packaging checks |
| ACP transport & telemetry | Shared Python ACP v1 stdio client capability negotiation, fail-closed validated results boundary, and sanitized Board/usage telemetry pass regression suites without expanding base dependencies |
| Preflight, findings & MCP | `code-mower preflight`, opt-in sanitized findings summaries, and read-only `audit_verdict_get` MCP pass unit and privacy checks without exposing raw diffs or transcripts |
| Gate, runner & CI hardening | Public-repo `pull_request_target` doctor check, worktree base-fetch skip, `submit-staged` seal propagation retry, 8 MiB transport cap, ephemeral `0o700` Codex scratch `TMPDIR`, auto-merge retry-loop authorization revalidation, stale-head audit comment skipping, and full Python 3.12–3.14 CI matrix on `release/*` pass |
| Release-event binding | Release-event runs derive the unique attempt-1 candidate run via paginated `scripts/release_candidate.py resolve-run` (verifying `total_count` completeness and remote tag peel) with zero reliance on retired cross-release variables |
| Unchanged product boundary | Board, Graphify, Slack, lifecycle telemetry, cloud schemas, provider authority, and privacy behavior remain compatible with v1.6.2 |
| Publish and reinstall | No-publish verification consumes the retained candidate; publication does not rebuild; GitHub and PyPI assets match byte-for-byte; release-event publication jobs remain disabled; canonical reinstall matches release identity |

The candidate normally soaks for at least 24 hours and receives two independent
clean install or upgrade passes. A shortened soak is permitted only if #1194
records the reason, risk, exact independent evidence, and rollback plan before
publication.

Raw source, diffs, prompts, transcripts, provider output, credentials, local
paths, private graph data, Slack content, and Board/session state remain local.

Follow [the v1.7.0 runbook](v170-release-runbook.md). Any source or packaged
document change after candidate creation invalidates the candidate. A failed,
missing, expired, rerun, or ambiguous candidate is a stop and does not authorize
a replacement build without newly reviewed release source.
