# v3.5.0 qualification contract and evidence matrix

This immutable contract defines acceptance for #1596. Record observations on
the release PR, #1596 and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-3.5.0-py3-none-any.whl`, `code_mower-3.5.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v3.5.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==3.5.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v3.4.0 (#1574, `72a204586928034833b84b849d7c06b637caf1c1`) and these 11
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1593 | `d9e694b44ceb6338cffe84f2c8c67d75fc396a62` | Require CodeMower.com parity check at every point release |
| #1595 | `66d68784e38a95aa24954b872d2b87e016a9ae34` | Sync README, architecture, Slack posture, and publish v3.5.0 roadmap |
| #1594 | `d22bfc74d0b1e945108c1b13d0f04badc0241527` | Isolate post-review verification from disposable checkout git files |
| #1597 | `c500ae6fc8111467be0de1c9e3d07bb8614f5e5b` | Add shared-workstation Rule 8 and read-only preflight stale-base warning |
| #1599 | `3d2ff230c3eac452c0c6afa64bc185d91db71c5d` | Harden debouncer backpressure retries, pending-key cap, and ack cleanup (closes #1586) |
| #1600 | `7f608ba5915b39c11ac9862dffec851a1a5898b9` | Extract `github_app/gate_decisions.py` helpers from `reconciler.py` |
| #1602 | `ab2770b8f89f4b8c33eca63e3f3dc8d635b3a7ec` | Extract `fleet_thin_upgrade.py` helpers from `doctor_fleet.py` |
| #1598 | `7bdb9893b9ac23a31877f92ae92d9772b9718abb` | Add turnkey topic `decide` CLI and broader `render_release.py` doc coverage |
| #1603 | `b1173f04baa08fc5f3aaac5e90a27b8dfd5725eb` | Emit opt-in fail-open Cloud Gate `reviewer_run` telemetry |
| #1601 | `afa16e73555f13330862a09df6417d8d49cef817` | Resolve `fleet_heartbeat.py` worker-mode recovery edge cases (closes #1581) |
| #1607 | `70d8036d1c7863a426e7315de6aa04796195cb3c` | Harden `self_update --refresh` `UV_NO_CACHE`, persist `worker-state.json`, close #1585 |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, package inventory, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 3.5.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v3.4.0 wheel (`551441f627d4ebedb3c4c2ea07bda6d57b35c0f3d51134220e13a3304ad0c933`, sdist `c5c82b60156784d943dab5a15dfa5179c4c507bd28b26da521624c5b25007162`) to the retained wheel and rehearse disposable rollback. |
| Release features | Verify opt-in Cloud Gate telemetry (`tests/test_cloud_gate_telemetry.py`), turnkey topic `decide` (`tests/test_decisions.py`), debouncer backpressure (`tests/test_webhook_debounce.py`), `fleet_heartbeat` recovery (`tests/test_fleet_heartbeat.py`), `self_update --refresh` and `worker-state.json` (`tests/test_self_update.py`, `tests/test_worker_service.py`), and preflight/Rule 8 (`tests/test_preflight.py`, `tests/test_agent_sync_rules.py`). |
| Post-publication fleet | After canonical PyPI publication, Railway Cloud Gate + worker/CLI rollout, and CodeMower.com parity sync, verify `code-mower doctor --fleet` (without `--skip-smoke`) passes with `0` failures across all configured worker lanes. |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on #1596 before publication).
Follow the [v3.5.0 runbook](v350-release-runbook.md).
