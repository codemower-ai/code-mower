# Code Mower v3.7.0 Release Notes

Code Mower v3.7.0 resolves all three v3.6.0 graduated P2 follow-ups (#1614, #1616, #1617), adds repeatable `--waive` support to `code-mower decide`, clarifies `doctor --fleet` hybrid `cloud_app` `version_pin` diagnostics, and continues modularizing `doctor_fleet.py` (`fleet_gh_api.py`) and `github_app/reconciler.py` (`github_app/steward.py`). These 7 merges build on v3.6.0 (#1620, `728bcbad597a68c79a44c3f514ebdd8436c569f5`).

## What changed

- **All three v3.6.0 graduated P2 follow-ups resolved (#1624, #1625, #1628):** Enforces strict-subset `/api/ingest` and legacy receipt validation in `cloud_client/operations.py` and documents 24h provider catalog snapshot throttling in `docs/cloud-sharing.md` (closes #1614; #1624); stops emitting gate evaluations for unverified failed peers, binds coalesced evaluation passes to their own trigger delivery IDs, and enforces the lane allowlist and wire-schema validation in `github_app/gate_events.py` (closes #1617; #1625); fixes partial-heartbeat resolved-repo, failure-to-warning, and casing transitions in `fleet_heartbeat.py` plus truncated verdict count/telemetry persistence across `worker.py` and `github_app/worker_api.py` (closes #1616; #1628).
- **Governance UX & fleet diagnostics (#1622, #1623):** Adds repeatable `--waive` support in a single decision comment for `code-mower decide` (`decisions.py`, `tools/decisions.py`; #1622) and clarifies `doctor --fleet` `version_pin` diagnostics for hybrid/unpinned `cloud_app` repositories (#1623).
- **Modular decomposition & posture sync (#1621, #1623, #1627):** Extracts `src/code_mower/fleet_gh_api.py` from `doctor_fleet.py` (#1623), extracts `summarize_snapshot_ci_for_steward` and `maybe_auto_merge_pr` from `github_app/reconciler.py` into `github_app/steward.py` (#1627), and syncs live v3.6.0 deployment posture, architecture, and v3.7.0 priorities (#1621).

## Upgrade

```bash
code-mower self-update --version 3.7.0 --refresh && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 3.7.0`. See [upgrade guide](https://github.com/codemower-ai/code-mower/blob/v3.7.0/docs/upgrade-existing-repo.md), [qualification](https://github.com/codemower-ai/code-mower/blob/v3.7.0/docs/v370-qualification.md), and [runbook](https://github.com/codemower-ai/code-mower/blob/v3.7.0/docs/v370-release-runbook.md). Rollback v3.6.0: wheel `b9ae88444aec89d0ef284ff3cf3fdaa351f30432f659ca7e8e56fb762e1a431d`, sdist `6e6da6c6633a794b2ff8c71c9d402e0433dbca7ccf130aaabeec8ebb0a37e146`.
