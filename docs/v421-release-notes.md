# Code Mower v4.2.1 Release Notes

Code Mower v4.2.1 resolves all 22 P2 hardening findings across the v4.2.0 Observe MCP server and Managed Reviewer (`#1695`, `#1697`, `#1698`, `#1699`, `#1703`, `#1705`, `#1708` in `#1714`, `#1715`, `#1716`, `#1717`, `#1721`, `#1722`), locks all 7 core trust invariants as mandatory non-graduating `P1` blockers across every audit rubric while extending `scripts/render_release.py` to `SECURITY.md` and `docs/v2-zero-workflow-onboarding.md` (`#1713`), ships the stateless split-privilege Managed Reviewer Cloud Run HTTP server and non-root Dockerfile (`#1718`), completes Phase 0 legacy decoupling slices D1–D3 (`#1719`, `#1720`), and locks post-v4.2.0 deployment posture, agent coordination ADR decisions, and the `v4.3.0` claim-ref amendment (`#1710`, `#1711`, `#1712`, `#1723`). These 14 merges build on v4.2.0 (#1709, `96b6aff222b33fb660b115b60934148358b1f438`).

## What changed

- **Observe MCP & Managed Reviewer hardening sweep (22 P2s fixed; #1714, #1715, #1716, #1717, #1721, #1722):** Closes `#1695`, `#1697`, `#1698`, `#1699`, `#1703`, and `#1705` (and `#1708` tracking) with reciprocal worktree `gitdir`/`commondir` validation, `O(n)` PEM redaction preserving non-PEM code, MCP roots invalidation and `openWorldHint` annotations, authoritative Cloud Gate Check Run and structured-findings trust, streamed byte-capped `gh` overlap checks with unambiguous refs, exact-SHA WIP reservation checks, custom lane identity/legacy trailer handling, strict `origin/HEAD` policy resolution, and fail-closed git discovery containment.
- **Trust-invariant P1 audit rubric & release-renderer pin hygiene (#1713):** Locks violations of the 7 core trust invariants as mandatory `P1` (non-graduating) or `P0` across `base-audit.md`, `CODEX_P2_VS_P3_RUBRIC`, `managed_reviewer`, and `docs/SECURITY.md`, and extends `scripts/render_release.py` and drift tests to cover root `SECURITY.md` and `docs/v2-zero-workflow-onboarding.md`.
- **Stateless Managed Reviewer Cloud Run HTTP server & Dockerfile (#1718):** Adds `managed_reviewer/server.py`, `managed_reviewer/__main__.py` (`serve` + `healthcheck`), and `docker/managed-reviewer.Dockerfile` (non-root, read-only rootfs) wired to API diff collection, tool-free adapters, and HMAC-SHA256 signed evidence envelopes.
- **Phase 0 legacy decoupling (D1–D3) & locked v4.3.0 roadmap/ADRs (#1710, #1711, #1712, #1719, #1720, #1723):** Decouples retained modules (`acp/telemetry.py`, `builder_runs.py`, `productivity_report.py`, `devin_work_orders.py`, `slack_readiness.py`, `control_surface_summary.py`) and live context CLI/prepare (`context_work_order.py`, `context_command.py`) from frozen legacy modules (`#1719`, `#1720`), and locks owner-confirmed agent coordination, T3 roadmap, and `v4.3.0` claim-ref amendment docs (`#1710`–`#1712`, `#1723`).

## Upgrade

```bash
code-mower self-update --version 4.2.1 --refresh && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 4.2.1`. See [upgrade guide](https://github.com/codemower-ai/code-mower/blob/v4.2.1/docs/upgrade-existing-repo.md), [qualification](https://github.com/codemower-ai/code-mower/blob/v4.2.1/docs/v421-qualification.md), and [runbook](https://github.com/codemower-ai/code-mower/blob/v4.2.1/docs/v421-release-runbook.md). Rollback v4.2.0: wheel `076180b37c63962187a335316857f760a9f3335bb160137ed580d3931b74fc8b`, sdist `4abfa5bba51ec2f92660b9f261f11984f2080d1bf7c7b81e24502b555e053a89`.
