# v2.2.0 qualification contract and evidence matrix

This immutable contract defines acceptance for #1386. Record observations on
the release PR, #1386 and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The reviewed release PR's actual `mergeCommit.oid` after independent review, CI and `code-mower/gate` pass on its exact head |
| Candidate | A unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-2.2.0-py3-none-any.whl`, `code_mower-2.2.0.tar.gz`, `candidate.json` and `rehearsal.json` |
| Publication | Annotated `v2.2.0` tag peeling to the same SHA, verified candidate run ID, no-publish run, production PyPI run and non-publishing release-event run |
| Installed release | `code-mower==2.2.0` downloaded from canonical PyPI, with digests matching the retained artifacts and GitHub assets |

## Source inventory

Require v2.1.0 (#1402, `e7a92096c63f1b607d5f59931453781233a82d41`) and these 12
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1406 | `67ac73c8eaaa425b634b638a8b82f2f8eba2cfba` | Align canonical guides and roadmap with published v2.1.0 baseline |
| #1407 | `d6ac5459537e1bdbbf7d5c9e1ff4106ab8814c66` | Reject `audit_publication.prepare_review` for unconfigured local lanes (#1404) |
| #1411 | `71328c2ae6eda2eb4eb67c68b8d7cd5fae040286` | Default `init --preset` to v2 zero-workflow with `--thin` opt-in and wire `antigravity_cli` opt-in gate support (#1405) |
| #1410 | `5b5f2db5825f8883c8c1916ffe2ca9192951f60f` | Add `code-mower calibration bench` subcommand, strict `--gate`, and version-bump detection |
| #1412 | `5c30a2b7fcadc5e44612e771d42b322adf2ec43d` | Add SQLite `GateStateStore` durable audit job queue and persistent policy store |
| #1409 | `bb91b527f605d8ebb1906c6457bdb0f10332ac4e` | Fix `doctor` `cloud_app` review hygiene (#1403), `fleet_heartbeat` stale covered entries (#1398), and `pipx --no-cache-dir` self-update |
| #1413 | `370518a05586f1618662ebfb5237b821fb5ab7b2` | Add built-in ROI telemetry CLI (`code-mower stats --repo`) |
| #1416 | `25d58ea5a68c52bd10864ae7314a574689aacc8f` | Archive pre-v2 docs under `docs/archive/` and add v2.2.0 deprecation warning on `--legacy-v1` init |
| #1414 | `f87d23625c035d36bb86474f547186654c9d57b1` | Add single-process outbound HTTPS `code-mower worker` daemon executor (`worker.py`) |
| #1415 | `09f6506713d2c6ca5a95f89787535b3523b8534d` | Wire `github_app` worker HTTP API, durable queue dispatch, signed DB policy sync, and `/data` volume mount |
| #1417 | `958af297263465079b9c56de832c18e3e845164f` | Add `code-mower worker` lifecycle CLI, LaunchAgent service, smoke, self-update, and `doctor --fleet` worker checks |
| #1419 | `a08c0206658c8069d81f1d1e17de198b7e39b73d` | Fix `/worker/heartbeat` wire compatibility, wait for `launchctl bootout`, resolve LaunchAgent `PATH`, default lanes to `("codex", "claude")`, and gate ambient `HOME` opt-in for Antigravity |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source and installation | Privacy, docs, package inventory and Python 3.12 through 3.14 CI pass. A clean Python 3.12 installation prints `code-mower 2.2.0` and imports from the installed wheel. Extras remain opt-in. |
| Upgrade and rollback | Upgrade the canonical v2.1.0 wheel (`065088d6f97719a6ac724e692a1236de137b754bd2f0b428d874a718ae0ff465`, sdist `3ad026aab277784256c28a5691f16cff6a3f2862837a224a8a8f95d96b09ce78`) to the retained wheel and rehearse disposable rollback. |
| Single worker daemon and durable queue | Verify `worker.py` (outbound HTTPS long-poll, `--concurrency`, bare-mirror + ephemeral worktree, isolated `HOME`/`TMPDIR` with explicit `CODE_MOWER_ALLOW_AMBIENT_ANTIGRAVITY_HOME=1` opt-in, 30s `/worker/heartbeat` wire compatibility and stale-SHA cancellation, HMAC-signed `/audit-verdicts`), `worker_service.py` (`worker` `init`, `run`, `smoke`, `self-update`, and `service` subcommands, `launchctl bootout` wait, LaunchAgent `PATH`, default `("codex", "claude")` lanes), `doctor --fleet` (`fleet.worker_online`, `fleet.worker_version`, `fleet.worker_smoke`), `github_app/state_store.py`, `github_app/worker_api.py` (`POST /worker/claim`, `POST /worker/heartbeat`, `GET /worker/status`, `POST /policy-sync`, lease-validated `POST /audit-verdicts`), `code-mower policy sync-cloud --apply --cloud-gate-url`, and `docker/gate.Dockerfile` `/data` mount. |
| Continuous calibration and ROI telemetry | Verify `code-mower calibration bench` (live provenance version-bump check, atomic baseline persistence, strict `--gate`) and `code-mower stats --repo` (`stats.py`: median open-to-merge latency, Round-1 pass rate, confirmed P0/P1 defects per kLOC, 14-day post-merge revert/hotfix rate). |
| v1 deprecation, docs archive, and DX fixes | Verify `docs/archive/` digest preservation, v2.2.0 deprecation warning on `--legacy-v1`, `init --preset` v2 default (`--thin` opt-in), `antigravity_cli` `lane_config` + opt-in `trigger_policy`, `audit_publication.prepare_review` unconfigured-lane rejection, `cloud_app` `provider.review_hygiene` exemption, `fleet_heartbeat.py` stale covered entry cleanup, `pipx --no-cache-dir` preservation in `self_update.py`, `tests/lineage_consumer_fixtures.py`, and `scripts/release_candidate.py resolve-run`. Existing installations remain compatible with v2.1.0 workflows. |

Require a 24-hour soak and two independent clean installation or upgrade passes
(or an owner-approved shorter soak recorded with reason, risk, evidence and
rollback plan on #1386 before publication). Follow the
[v2.2.0 runbook](v220-release-runbook.md) and keep private state out of public
evidence.
