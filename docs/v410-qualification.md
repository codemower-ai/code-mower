# v4.1.0 qualification contract and evidence matrix

This immutable contract defines acceptance for v4.1.0. Record observations on
the release PR and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-4.1.0-py3-none-any.whl`, `code_mower-4.1.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v4.1.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==4.1.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v4.0.0 (#1657, `f9eec70d8ba790604cb1ab414cac65604a357482`) and these 17
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1626 | `e007e61c5dde5b1e090189ab37584925e156f3cc` | Bump optional `coworker` `mcp` bound to `>=2.2.0,<2.5` |
| #1658 | `2ec5e9315c4306edf7a832ab4821e3b85e8ed615` | Sync v4.0.0 architecture, roadmap, and onboarding guides |
| #1659 | `16e5ccef5356204e170f14c2341f3d3d3d24340e` | Fix Cloud Gate telemetry ingest ack, `#1652` config bugs, and v4.0 CLI/rules cleanup |
| #1662 | `4b0f6846b1c386f7c2205ffa67e6eee814bf1945` | Harden bare mirror cloning and pin `/api/ingest` 12-key receipt contract |
| #1663 | `25fc187bb1106e4560397eb61c249d4734f9f500` | Support owner-wildcard allowlists and isolate poll `ContractError` |
| #1660 | `ca19540b1b65c7b53cf872f64e5c38dfdf276c3e` | Drop explicit `p2_round_limit` override and retire `calibration-bench.yml` |
| #1666 | `d4a50285538a01a19182e929dc913a293662ecd4` | Extract shared `fleet_exec` helpers and decouple fleet callers from `runners.py` |
| #1664 | `1e64ec28344d4eb909d3d069209ccf079ec9607b` | Retire `antigravity-shadow-audit.yml` and shadow helper scripts |
| #1669 | `b0f0deb1fd8e80c42bfad57267ed98fa77a270ad` | Move secret-env atomic I/O, plist, and SSH helpers into `fleet_exec` |
| #1661 | `467f9d8a4a33b4c6609c909df41d470e90b5eba0` | Verify `PATH` CLI version in `upgrade --fleet` and remove legacy rules wording |
| #1668 | `d7264b44f80be705436ab7f041c9bff8d12c63f3` | Add authenticated S2S `POST /internal/decisions` endpoint |
| #1667 | `0048ec974a3255ed75f6500496751752a663783f` | Add `ci_required` policy knob and `init` starter CI workflow offer |
| #1670 | `12cee5e122126d5c8311c0e915145d6f8a556c92` | Move probe and smoke helpers into `fleet_exec` and decouple `worker_service` and `app_create` |
| #1671 | `af84c6222009da3e138dfdf0464fdf58b2820d6a` | Purge legacy `tools/` mirrors and `templates/lanes/` |
| #1674 | `94dea45977371eac3e5442336fcef47d96180dd7` | Purge legacy self-hosted Actions `runners.py` module and CLI command |
| #1673 | `92bf3db63abb49d8ecbbb005988fc52b5597006b` | Purge legacy GitHub Actions, self-hosted runner, and v1 adoption doctor checks |
| #1675 | `cb5dac0b73cb9e86b3b5c8554fa12c0e3f5248b4` | Purge legacy `migration.py`, `package*.py`, and package manifest |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, `python -m code_mower.release_readiness --json`, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 4.1.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v4.0.0 wheel (`5437930e25bd8bb212b164639e55cbe10485ff52ddde6a10aa7acc9fe6496dfb`, sdist `a00a9dfc9bf2a0b9ee26a1435a15f7c430f4e364018599aa1baa2584534495fe`) to the retained wheel and rehearse disposable rollback. |
| Release features | Verify owner-wildcard allowlists & poll error isolation (`tests/test_github_app_wildcard_allowlist.py`), S2S `POST /internal/decisions` (`tests/test_github_app_internal_decisions.py`), `ci_required` & `init` starter CI (`tests/test_ci_required_and_init.py`, `tests/test_policy_spec.py`), bare mirror & `/api/ingest` 12-key receipt (`tests/test_worker_mirror_resilience.py`, `tests/test_ingest_receipt_contract.py`), `fleet_exec` & `PATH` shadowing (`tests/test_fleet_exec.py`, `tests/test_upgrade_fleet.py`), and zero-legacy purge contracts (`tests/test_release_contract.py`, `tests/test_release_hygiene.py`, `tests/test_cli_core_surface.py`). |
| Post-publication fleet | After canonical PyPI publication, Railway Cloud Gate + worker/CLI rollout, and CodeMower.com `release-facts` + `npm run release:parity` sync, verify `code-mower doctor --fleet` (without `--skip-smoke`) passes with `0` failures across all configured worker lanes. |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on the release PR before
publication). Follow the [v4.1.0 runbook](v410-release-runbook.md).
