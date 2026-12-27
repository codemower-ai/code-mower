# Code Mower v3.6.0 Release Notes

Code Mower v3.6.0 adds opt-in fail-open Cloud Gate evaluation and PR lifecycle events (`github_app/gate_events.py` -> `codemower.com` `/api/internal/gate/events`), `code-mower decide --post --wait` governance UX (`decide_wait.py`), UUIDv5 + 24h local TTL deduplication for `provider_catalog_snapshot` telemetry, bounded retries for PyPI lookups and fleet `gh api` calls, resolution of all three v3.5.0 graduated P2 follow-ups (#1604, #1605, #1606), and modular extractions from `doctor_fleet.py` and `reconciler.py`. These 8 merges build on v3.5.0 (#1608, `9644acd3d2de300a230366a32f0508215aec791c`).

## What changed

- **Cloud Gate internal evaluation & PR lifecycle events (#1613):** Adds opt-in, fail-open, metadata-only `src/code_mower/github_app/gate_events.py` emitting `code_mower.gateEvent.v1` evaluation and PR lifecycle events to `codemower.com` `/api/internal/gate/events` (gated on `CODE_MOWER_GATE_S2S_SECRET` + `CODE_MOWER_GATE_EVENTS_ENDPOINT` / `CODE_MOWER_CLOUD_ENDPOINT`).
- **Governance UX & telemetry deduplication (#1611, #1619):** Adds `--wait` (with `--wait-timeout` / `--wait-interval`) to `code-mower decide --post` via `src/code_mower/decide_wait.py` to poll `code-mower/gate` on the exact head SHA (#1619); deduplicates `provider_catalog_snapshot` uploads with deterministic UUIDv5 IDs and a 24h local TTL throttle (#1611).
- **Retry hardening & v3.5.0 P2 follow-ups (#1610, #1612):** Hardens `self_update.py` PyPI propagation lookups and `doctor_fleet.py` `gh api` calls with bounded retries (#1610); resolves all three v3.5.0 graduated P2 follow-ups across `decisions.py`, `cloud_telemetry.py`, `worker.py`, and `fleet_heartbeat.py` (closes #1604, #1605, #1606; #1612).
- **Modular decomposition & posture sync (#1609, #1615, #1618):** Moves fleet upgrade orchestration from `doctor_fleet.py` to `fleet_thin_upgrade.py` (#1615), extracts P2 follow-up helpers from `github_app/reconciler.py` to `github_app/gate_decisions.py` (#1618), and syncs live v3.5.0 posture, architecture, and v3.6.0 roadmap docs (#1609). Three auto-filed P2 follow-ups (#1614, #1616, #1617) are tracked for the next release.

## Upgrade

```bash
code-mower self-update --version 3.6.0 --refresh && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 3.6.0`. See [upgrade guide](https://github.com/codemower-ai/code-mower/blob/v3.6.0/docs/upgrade-existing-repo.md), [qualification](https://github.com/codemower-ai/code-mower/blob/v3.6.0/docs/v360-qualification.md), and [runbook](https://github.com/codemower-ai/code-mower/blob/v3.6.0/docs/v360-release-runbook.md). Rollback v3.5.0: wheel `11706110996befde132b43e781db38482d19b035b345eff40e9001dd22f3e4fd`, sdist `e036d82b7240426d64cca13c5046b49fc8d556ec1048164df88730b6c0f2d438`.
