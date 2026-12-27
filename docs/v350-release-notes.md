# Code Mower v3.5.0 Release Notes

Code Mower v3.5.0 adds opt-in fail-open Cloud Gate `reviewer_run` telemetry (`github_app/cloud_telemetry.py`), turnkey `code-mower decide --pr <N> --resolves <protected_path|pr_size>` governance, hardened `self-update --refresh` (`UV_NO_CACHE=1`/retry) and persistent `worker-state.json` worker identity, shared-workstation Rule 8 and read-only preflight stale-base warnings, debouncer backpressure and `fleet_heartbeat.py` recovery fixes, isolated Devin post-review verification, and modular extractions from `reconciler.py` and `doctor_fleet.py`. These 11 merges (#1596) build on v3.4.0 (#1574, `72a204586928034833b84b849d7c06b637caf1c1`).

## What changed

- **Cloud Gate telemetry & worker metadata forwarding (#1603):** Adds opt-in, fail-open Cloud Gate -> CodeMower.com `reviewer_run` telemetry (`src/code_mower/github_app/cloud_telemetry.py`, gated on `CODE_MOWER_CLOUD_ENDPOINT` + `CODE_MOWER_CLOUD_TOKEN`) with worker verdict metadata forwarding (`duration_seconds`, `effort`, `model`, `finding_count`, and severity counts).
- **Zero-friction upgrades, persistent worker identity & P2 follow-ups (#1599, #1601, #1607):** Hardens `self_update.py --refresh` with `UV_NO_CACHE=1` and retries, persists `~/.local/state/code-mower/worker-state.json`, and resolves short-hostname domain collisions in `worker_service.py` (closes #1585, #1607); resolves `fleet_heartbeat.py` worker-mode recovery edge cases (closes #1581, #1601); hardens `github_app/debounce.py` backpressure retries, pending-key cap, and coalesced queue ack cleanup (closes #1586, #1599).
- **Turnkey decisions, shared-workstation rules & isolation (#1594, #1597, #1598):** Adds `code-mower decide --pr <N> --resolves <protected_path|pr_size>` and broadens `scripts/render_release.py` doc coverage (#1598); adds Shared-Workstation Rule 8 to `agent_sync_rules.py` and `integrations/devin-bot/playbook.md` plus read-only stale-base warnings in `preflight.py` (#1597); isolates Devin post-review verification from disposable checkout git files (#1594).
- **Modular decomposition & release posture (#1593, #1595, #1600, #1602):** Extracts `src/code_mower/github_app/gate_decisions.py` from `reconciler.py` (#1600) and `src/code_mower/fleet_thin_upgrade.py` from `doctor_fleet.py` (#1602); requires CodeMower.com parity verification at every point release (#1593) and aligns README, architecture, Slack posture, and v3.5.0 roadmap docs (#1595).

## Upgrade

```bash
code-mower self-update --version 3.5.0 --refresh && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 3.5.0`. See [upgrade guide](https://github.com/codemower-ai/code-mower/blob/v3.5.0/docs/upgrade-existing-repo.md), [qualification](https://github.com/codemower-ai/code-mower/blob/v3.5.0/docs/v350-qualification.md), and [runbook](https://github.com/codemower-ai/code-mower/blob/v3.5.0/docs/v350-release-runbook.md). Rollback v3.4.0: wheel `551441f627d4ebedb3c4c2ea07bda6d57b35c0f3d51134220e13a3304ad0c933`, sdist `c5c82b60156784d943dab5a15dfa5179c4c507bd28b26da521624c5b25007162`.
