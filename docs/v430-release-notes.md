# Code Mower v4.3.0 Release Notes

Code Mower v4.3.0 ships Agent Coordination Phase 2 — vendor-independent `cm-claim/<task-id>` create-only claim refs and `code-mower claim` (`#1754`, `#1760`, `#1761`), preview-by-default `code-mower agent-request` helpers with `--apply` and fail-closed `--human-authorized` gates (`#1757`, `#1760`), and transient-vs-stalled request escalation heuristics in `mower_request_status` and `mower_agent_inbox` (`#1762`, `#1766`) — resolves all three v4.2.2 Observe/Inbox P2s (`#1755`), and retires the legacy Step 16 `cloud board-snapshot` release-readiness checks and runbook section (`#1763`, `#1764`). These 9 merges build on v4.2.2 (#1753, `4e3703cba272b9d1deb20301e2c87810c00575b3`).

## What changed

- **Vendor-independent claim refs & stale-claim pairing (`claim_refs.py`, `code-mower claim`; #1754, #1760, #1761):** Adds create-only `cm-claim/<task-id>` remote claim refs, `<vendor>/<task-id>` branch helpers, branch/commit ancestry checks, and paired stale-claim warning suppression in `mower_work_in_progress` when the active vendor branch is live.
- **Preview-by-default `code-mower agent-request` CLI (`agent_request_cli.py`; #1757, #1760):** Adds deterministic preview/`--apply` helpers across all 9 agent coordination actions with fail-closed `--human-authorized` enforcement for `implement`, supersede validation, and zero `builder:<vendor>` provenance leakage.
- **Observe MCP inbox, overlap & transient-vs-stalled escalation hardening (#1755, #1762, #1766):** Prioritizes open threads with bounded cursor pagination and sanitized per-repo diagnostics in `mower_agent_inbox`, clarifies empty-diff guidance in `mower_check_overlap` while preserving `schema_version: "1.0"`, and classifies transient vs stalled request waits with owner-hold gate wording and audit rerun ordering.
- **Release runbook & readiness cleanup (#1763, #1764):** Removes retired Step 16 `cloud board-snapshot` assertions from `release_readiness.py`, `docs/pypi-release.md`, and unit tests.

## Upgrade

```bash
code-mower self-update --version 4.3.0 --refresh && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 4.3.0`. See [upgrade guide](https://github.com/codemower-ai/code-mower/blob/v4.3.0/docs/upgrade-existing-repo.md), [qualification](https://github.com/codemower-ai/code-mower/blob/v4.3.0/docs/v430-qualification.md), and [runbook](https://github.com/codemower-ai/code-mower/blob/v4.3.0/docs/v430-release-runbook.md). Rollback v4.2.2: wheel `ea98db36fdf5c14005af75e4b11539b4865787bc01b82a02ffa656f647225976`, sdist `1cea3163ec82ffecc22f75ccf17c9c6a25011e8af5a07c49b1e3bb0751e937a6`.
