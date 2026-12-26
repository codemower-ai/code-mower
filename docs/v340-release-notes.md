# Code Mower v3.4.0 Release Notes

Code Mower v3.4.0 delivers ~3x faster sharded PR CI, a 45x faster cold CLI module import (`740ms` -> `16ms`), bounded trailing-edge commit-SHA webhook debouncing and self-echo webhook suppression for Cloud Gate bursts, resilient Day-2 fleet upgrades with compact `doctor --fleet` summary tables, isolated Devin CLI workspace auditing, and modular decomposition of monolithic test suites and core modules. These 16 merges (#1574) build on v3.3.1 (#1569, `d017cb0db077e86f956fa56c5abc460aaddd84c9`).

## What changed

- **CI velocity, 45x CLI startup & test de-monolithing (#1577, #1582, #1583, #1588, #1589, #1590, #1591):** Defers 55 eager subcommand imports in `src/code_mower/cli.py` (`740ms` -> `16ms` cold import, #1582); broadens fail-closed `scripts/classify_ci_scope.py` with honest `cli.py` lazy boundary edges and content-only `M` handling (#1577, #1588); shards Python 3.12 unit tests 3-way across parallel runners with deterministic LPT balancing (#1577, #1583); splits monolithic `tests/test_github_app.py` (9.6k LOC) into 5 modules (#1589) and `tests/test_release_hygiene.py` (8.5k LOC) into 4 modules (#1590); fixes `test_app_create.py` thread teardown and `self_update` monotonic clock forwarding (#1588, #1591).
- **Webhook storm resilience & Cloud Gate decomposition (#1572, #1579, #1587):** Suppresses verified self-echo `code-mower/gate` status and non-terminal CI webhooks (#1572); adds bounded trailing-edge commit-SHA webhook debouncing (`src/code_mower/github_app/debounce.py`, default `5s` async with `max_wait` cap and fail-closed queue admission, #1579); extracts stateless data models into `src/code_mower/github_app/models.py` (#1587).
- **Fleet upgrade reliability, ops UX & isolation (#1575, #1578, #1580, #1584):** Normalizes `worker_id` hostname drift in `worker_service.py` and adds `/livez` + authenticated `/worker/status` fallback to `upgrade --fleet --skip-cloud-gate` (#1578); adds `--worker-host` / `--skip-worker` parity to `fleet_heartbeat.py` and compact per-repo summary tables to `doctor --fleet` (#1575); extracts `src/code_mower/fleet_health_checks.py` (#1584); isolates the Devin CLI audit lane from PR workspace config and operator `$HOME` (#1580).
- **Release automation & tracked P2 follow-ups (#1573, #1576):** Resolves #1557 and #1568, enables `--devin` natively in policy v2 doctor checks, extends `scripts/render_release.py` to active supporting docs, and aligns architecture and roadmap docs (#1573, #1576).

## Upgrade

```bash
code-mower self-update --version 3.4.0 --refresh && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 3.4.0`. See [upgrade guide](https://github.com/codemower-ai/code-mower/blob/v3.4.0/docs/upgrade-existing-repo.md), [qualification](https://github.com/codemower-ai/code-mower/blob/v3.4.0/docs/v340-qualification.md), and [runbook](https://github.com/codemower-ai/code-mower/blob/v3.4.0/docs/v340-release-runbook.md). Rollback v3.3.1: wheel `6eae7a14ea9dd723e7716efb5e41f43ca60d095284d78a61982458299134c105`, sdist `d605be6a5270b1a7058e7f0215f0445324447dd29b39e0d5982b8977c03394a2`.
