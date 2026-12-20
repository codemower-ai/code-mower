# Code Mower v2.2.0 Release Notes

Code Mower v2.2.0 introduces the single-process `code-mower worker` daemon and
durable SQLite worker queue / DB policy store on the Hosted Cloud Gate, ships
continuous calibration gating (`code-mower calibration bench`) and built-in ROI
telemetry (`code-mower stats --repo`), archives pre-v2 planning docs with v1
`init` deprecation guidance, and closes post-v2.1.0 developer-experience
carry-overs. The 12 merges covered by #1386 build on v2.1.0 (#1402,
`e7a92096c63f1b607d5f59931453781233a82d41`).

## What changed

- **Single `code-mower worker` daemon and lifecycle CLI.**
  Added a single outbound HTTPS long-poll audit worker executor (`worker.py`)
  supporting `--concurrency`, local bare-mirror + ephemeral worktree checkouts,
  isolated `HOME`/`TMPDIR` reviewer execution, 30s heartbeats with immediate
  stale-SHA process-group cancellation, private-repo Git authentication, and
  HMAC-signed `/audit-verdicts` reporting (#1414). Added `worker_service.py`
  and the `code-mower worker` lifecycle CLI (`init`, `run`, `smoke`,
  `self-update`, `service install|status|restart|remove` for a single macOS
  LaunchAgent + mode-`0600` `~/.config/code-mower/worker.env`), plus
  `code-mower doctor --fleet` worker health checks (`fleet.worker_online`,
  `fleet.worker_version`, `fleet.worker_smoke`; #1417). Aligned the
  `/worker/heartbeat` wire protocol between `worker.py` and `worker_api.py`,
  waited for `launchctl bootout` unload before `bootstrap`, populated
  Homebrew/`~/.local/bin` `PATH` in LaunchAgent plists, defaulted worker lanes
  to `("codex", "claude")`, and gated ambient `HOME` exposure for Antigravity
  behind explicit `CODE_MOWER_ALLOW_AMBIENT_ANTIGRAVITY_HOME=1` opt-in (#1419).
- **Railway durable SQLite job queue, worker HTTP API, and DB policy store.**
  Added stdlib SQLite `GateStateStore` (`github_app/state_store.py`) for
  durable audit job queuing with lease tokens/TTL, stale-SHA supersession,
  1x `infra_error` retry, worker heartbeats, and persistent per-repo policy
  projections (#1412). Wired `github_app/worker_api.py` into the Hosted Cloud
  Gate HTTP server (`POST /worker/claim`, `POST /worker/heartbeat`,
  `GET /worker/status`, `POST /policy-sync`, lease-validated
  `POST /audit-verdicts`, anonymized `/readyz` `worker_pool`), live
  `Reconciler` queue dispatch and DB policy overlay, signed
  `code-mower policy sync-cloud --apply --cloud-gate-url`, and non-root `/data`
  volume support in `docker/gate.Dockerfile` (#1415).
- **Continuous calibration gate and built-in ROI telemetry.**
  Added `code-mower calibration bench` with live reviewer CLI/model provenance
  version-bump detection, atomic baseline persistence, and strict `--gate`
  exit-code enforcement (#1410). Added `code-mower stats --repo` (`stats.py`)
  reporting median open-to-merge latency, Round-1 pass rate, confirmed P0/P1
  defects caught per kLOC, and 14-day post-merge revert/hotfix rate directly
  from attested PR history (#1413).
- **v1 retirement preparation, pre-v2 docs archive, and post-v2.1.0 fixes.**
  Archived pre-v2 historical planning and audit documents cleanly under
  `docs/archive/` while adding v2.2.0 deprecation guidance to legacy v1
  `--legacy-v1` `init` scaffolding (#1416). Defaulted `code-mower init --preset`
  to v2 zero-workflow `.code-mower/policy.yml` with explicit `--thin` opt-in
  and wired `antigravity_cli` lane config (`github-actions[bot]`,
  `decision_coverage=True`) plus opt-in `trigger_policy` / `enabled_by_default`
  support in Actions-mode gate templates (#1405, #1411). Rejected
  `audit_publication.prepare_review` for unconfigured local lanes (#1404,
  #1407), exempted `gate.publisher=cloud_app` from workflow-based
  `provider.review_hygiene` checks while failing closed on competing Actions
  gate publishers (#1403), fixed stale covered entries in `fleet_heartbeat.py`
  (#1398), preserved `--no-cache-dir` during `pipx` `self-update` (#1409), and
  aligned canonical guides with the published v2.1.0 baseline (#1406).

## Upgrade

After confirming the tag and package on the selected index, upgrade a managed
v2.1.0 installation and verify the executable.

```bash
code-mower self-update --version 2.2.0
hash -r
code-mower --version
code-mower agent sync-rules
```

Expect `code-mower 2.2.0`. Follow the [upgrade guide](upgrade-existing-repo.md)
and [qualification contract](v220-qualification.md). The v2.1.0 rollback
reference uses wheel `065088d6f97719a6ac724e692a1236de137b754bd2f0b428d874a718ae0ff465`
and sdist `3ad026aab277784256c28a5691f16cff6a3f2862837a224a8a8f95d96b09ce78`.
Follow the [runbook](v220-release-runbook.md) for owner approval and publication.
