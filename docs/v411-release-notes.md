# Code Mower v4.1.1 Release Notes

Code Mower v4.1.1 hardens `upgrade --fleet` PATH-probe, `uv` receipt, `pip --user`, and installer symlink checks (`#1678`, closes `#1665`), exempts verified pure file deletions from the `pr_size` guardrail while summarizing deleted-only files in oversized Claude audit diffs (`#1680`), adds deterministic per-host+install `worker_id` identity with `/readyz` isolation for quarantined single-PR `ContractError` failures (`#1682`), emits HMAC-signed `code_mower.gateInstallationSync.v1` payloads to `/api/internal/gate/sync-installation` for wildcard and installation webhooks (`#1681`), stops flagging valid `CODE_MOWER_DECISION` comments as P3 when authorities are unset while sorting P0–P2 blocking findings ahead of P3s before every cap/truncation (`#1679`), and syncs active docs and roadmap with v4.1.0 (`#1677`). These 6 merges build on v4.1.0 (#1676, `0d260a4f3b37a88ce3a833741f19b15618db0fa6`).

## What changed

- **Fleet upgrade hardening & installer checks (#1678, closes #1665):** Hardens `upgrade --fleet` PATH-probe verification, `uv` receipt checks, `pip --user` detection, and installer symlink validation across `upgrade_fleet.py`, `self_update.py`, and `worker_upgrade.py`.
- **Pure-deletion `pr_size` exemption & oversized Claude diff summaries (#1680):** Exempts verified pure file deletions from the `pr_size` guardrail in Cloud Gate and summarizes deleted-only files when truncating oversized Claude audit diffs.
- **Deterministic worker identity, `/readyz` isolation & installation sync webhooks (#1681, #1682):** Derives a deterministic per-host+install `worker_id` to avoid stale heartbeats on restart and isolates quarantined single-PR `ContractError` failures from `/readyz` (`#1682`), and emits HMAC-signed `code_mower.gateInstallationSync.v1` payloads to `/api/internal/gate/sync-installation` for wildcard and installation webhooks (`#1681`).
- **Audit decision-marker & severity-sorting fixes + docs sync (#1677, #1679):** Stops flagging valid `CODE_MOWER_DECISION` comments as P3 `unauthorized decision marker` when authorities are unset, sorts P0–P2 blocking findings ahead of P3s before every cap/truncation across audit runners and publication (`#1679`), and syncs active docs and roadmap with v4.1.0 (`#1677`).

## Upgrade

```bash
code-mower self-update --version 4.1.1 --refresh && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 4.1.1`. See [upgrade guide](https://github.com/codemower-ai/code-mower/blob/v4.1.1/docs/upgrade-existing-repo.md), [qualification](https://github.com/codemower-ai/code-mower/blob/v4.1.1/docs/v411-qualification.md), and [runbook](https://github.com/codemower-ai/code-mower/blob/v4.1.1/docs/v411-release-runbook.md). Rollback v4.1.0: wheel `199db82bb761492f8822a91b49fd46be58d1dc80af21b8ed17720b85572920a0`, sdist `7608f89bb63ac537957e16470545d2529ab81da5607ce40d36879bf2a9330b1c`.
