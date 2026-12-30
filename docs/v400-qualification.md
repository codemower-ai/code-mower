# v4.0.0 qualification contract and evidence matrix

This immutable contract defines acceptance for v4.0.0. Record observations on
the release PR and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-4.0.0-py3-none-any.whl`, `code_mower-4.0.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v4.0.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==4.0.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v3.7.0 (#1629, `c457296d0b65216aaea2a757c5a749a8fecf682a`) and these 26
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1630 | `181af7851db4460c51008b40ade2dcd66a81dcc5` | Sync v3.7.0 live 8-repo posture, architecture, and roadmap |
| #1631 | `ede132bba7e7c9cde38a8d91fa516a8c61b6c2d6` | Sync roadmap with shipped CodeMower.com v1.4.0 |
| #1632 | `908227cda829943684aec734a3bbeb6dec907dd5` | Recognize verified external non-LLM dependency bots (`builder:external-bot`) |
| #1633 | `3b8095c3b437f5a5454617072bb3217df078949a` | Solo 2-round P2 ergonomics and permanent `decide`/`council` rules |
| #1634 | `9c37acf09b84377f30e615f202b57fd7585158a3` | Harden PyPI propagation retries, preflight worktree cleanup, and CI catalog dedup |
| #1636 | `94b025bcf319a8a4fa7b187a21e4111e30a0cec9` | Extract `fleet_legacy_scan` predicates and segment lexer |
| #1635 | `222559a1ac66b7943228e1cd6f511a2f937dae16` | Add zero-config multi-model `code-mower council` command |
| #1637 | `dad7780649e4ee584d5e0ce1bf5c2f41759ea268` | Extract shell-parsing helpers into `fleet_legacy_scan` |
| #1639 | `69a9a8368aaabde4eea1fb28b37ab6636653d003` | Finish extracting legacy workflow scanner into `fleet_legacy_scan` |
| #1640 | `60adb0c08882441d9fd67d80dc24c5e2a65ba961` | Extract `fleet_repo_checks` file, policy, and pin helpers |
| #1638 | `d3e49f1be1f5ba2be8796594b5ecc5f01fd9a2c3` | Add PR context fields and `worker_heartbeat` events to `gate_events` |
| #1641 | `bd7f9d0c4f2c3b0918a7ddb27d8b9b865dab405d` | Extract per-repo sub-check helpers into `fleet_repo_checks` |
| #1642 | `69160646b6163838caa48250779ecb4289773aa1` | Extract `gate_evaluator` check, builder, and lane helpers |
| #1643 | `caf4b77b92d5e14bbfa4de6e019ded6df60048bb` | Extract `_inspect_repo` and `PruneBranchFn` into `fleet_repo_checks` |
| #1644 | `130768b0727b125581d4e84cadbb3b8908ab129e` | Extract rolling PR comment helpers into `pr_comments` |
| #1645 | `a5813b3a7caf6f8e50e0c5a61d44bd275631876b` | Extract publication attestation and audit identity validators into `gate_evaluator` |
| #1646 | `db2c69b6994ad100680a87027c828b4f12cfc276` | Probe local CLI `lane_health` on worker claim and heartbeat |
| #1647 | `e5c47b33e2d4640c34bd2249891ce289f45c6886` | Extract owner approval and PR size guardrail helpers into `gate_evaluator` |
| #1648 | `d9c2c6bbbd44d9ac503c31d5f5898ff41f2b159d` | Extract exact-HEAD verdict, auto-approve, and P2-cap helpers into `gate_evaluator` |
| #1649 | `824420e6b3e02b1165447fd06526f0566baac42b` | Wave V4-A fleet & upgrade zero-legacy simplification |
| #1650 | `866344efaa75b56ba93e749fb5a059e103bd28a9` | Wave V4-B drop legacy Actions attestation, commit-status audits, and v1 policy from `github_app` |
| #1651 | `fec551d7627c253b7b9e8bafe6bc2efe255e5616` | Wave V4-C `agent_rules` & `config` zero-legacy simplification |
| #1653 | `d62289304c92faa1057f624e63eca8a663863518` | Adapt unified diff context lines (`80, 20, 3`) for large Codex diffs |
| #1654 | `bd6113d245893502e8424b537e46ff239b195244` | Extract Reconciler pipeline stage 1 (`runtime.py`) and add `--resolves test_integrity` |
| #1655 | `b155ec62577c872dab67eb9dc1d23cad4ca9fa91` | Extract `snapshot_builder` and move PR steward methods into `steward.py` |
| #1656 | `8c72f07ccf4bdce6bd76e7911e05c942c9e2ad0a` | Extract `poller`, post-gate `audit_dispatch` ops, and remove `_reconciler_mod` |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, package inventory, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 4.0.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v3.7.0 wheel (`fee226f48e425deee22e1c95579b40f1ac0ad13ac9787faa902b9032ff4c42cb`, sdist `6c785f7d238968154bba9f1b15dd27c022339dc91d66681e1f1dcaf8ed0a1d6a`) to the retained wheel and rehearse disposable rollback. |
| Release features | Verify zero-legacy Cloud Gate & acyclic pipeline (`tests/test_github_app_*.py`, `tests/test_pr_steward.py`), fleet/upgrade/rules simplification (`tests/test_doctor_fleet.py`, `tests/test_upgrade_zero_workflow.py`, `tests/test_upgrade_fleet.py`, `tests/test_agent_rules.py`), `code-mower council` (`tests/test_council.py`), solo 2-round P2 + `--resolves test_integrity` (`tests/test_decisions.py`, `tests/test_p2_cap.py`), `builder:external-bot` (`tests/test_builder_lineage.py`), PR context + `worker_heartbeat` + `lane_health` (`tests/test_gate_events.py`, `tests/test_github_app_worker_api.py`), and reliability hardening (`tests/test_preflight.py`, `tests/test_self_update.py`, `tests/test_codex_audit_pr.py`). |
| Post-publication fleet | After canonical PyPI publication, Railway Cloud Gate + worker/CLI rollout, and CodeMower.com `release-facts` + `npm run release:parity` sync, verify `code-mower doctor --fleet` (without `--skip-smoke`) passes with `0` failures across all configured worker lanes. |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on the release PR before
publication). Follow the [v4.0.0 runbook](v400-release-runbook.md).
