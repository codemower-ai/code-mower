# v3.7.0 qualification contract and evidence matrix

This immutable contract defines acceptance for v3.7.0. Record observations on
the release PR and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-3.7.0-py3-none-any.whl`, `code_mower-3.7.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v3.7.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==3.7.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v3.6.0 (#1620, `728bcbad597a68c79a44c3f514ebdd8436c569f5`) and these 7
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1621 | `7cc360b36fc8e7323d5f875fa04237c5f9e7b1d2` | Sync live v3.6.0 deployment posture and v3.7.0 priorities |
| #1622 | `1ecb9146ae008a49c97a31b26a886001df3346e1` | Support repeatable `--waive` in `code-mower decide` (`decisions.py`, `tools/decisions.py`) |
| #1623 | `75411cadae7714b5d5dba74ed6f3b1e05870261e` | Clarify `doctor --fleet` hybrid `cloud_app` `version_pin` diagnostics and extract `fleet_gh_api.py` |
| #1625 | `36c728d5d5283170b3b5181d0b0588fe0f86baf8` | Resolve `#1617`: verify shared-head peers, bind coalesced delivery IDs, and validate `gate_events.py` schema/lanes |
| #1627 | `5bf2b76cf6a0765e2d674e864a5fde40bebdc051` | Extract steward CI summary and auto-merge helpers from `reconciler.py` into `steward.py` |
| #1624 | `6c7d88dbaeb999d436f7bff618a709467c684e9d` | Resolve `#1614`: enforce strict-subset `/api/ingest` and legacy receipt validation and document 24h catalog throttling |
| #1628 | `e5d1a069e3434a979be5558b22729ecbaa2054ef` | Resolve `#1616`: fix partial-heartbeat transitions and truncated verdict count/telemetry persistence |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, package inventory, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 3.7.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v3.6.0 wheel (`b9ae88444aec89d0ef284ff3cf3fdaa351f30432f659ca7e8e56fb762e1a431d`, sdist `6e6da6c6633a794b2ff8c71c9d402e0433dbca7ccf130aaabeec8ebb0a37e146`) to the retained wheel and rehearse disposable rollback. |
| Release features | Verify repeatable `--waive` (`tests/test_decisions.py`), hybrid `cloud_app` `version_pin` diagnostics and `fleet_gh_api.py` (`tests/test_doctor_fleet.py`), `#1614` catalog upload receipt validation (`tests/test_provider_catalog_dedup.py`), `#1617` peer verification and `gate_events.py` schema/lane allowlist (`tests/test_gate_events.py`, `tests/test_github_app_coordination.py`), `#1616` heartbeat transitions and verdict count/telemetry persistence (`tests/test_fleet_heartbeat.py`, `tests/test_cloud_gate_telemetry.py`, `tests/test_github_app_worker_api.py`), and steward extraction (`tests/test_pr_steward.py`). |
| Post-publication fleet | After canonical PyPI publication, Railway Cloud Gate + worker/CLI rollout, and CodeMower.com `release-facts` + `npm run release:parity` sync, verify `code-mower doctor --fleet` (without `--skip-smoke`) passes with `0` failures across all configured worker lanes. |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on the release PR before
publication). Follow the [v3.7.0 runbook](v370-release-runbook.md).
