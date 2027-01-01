# v4.2.2 qualification contract and evidence matrix

This immutable contract defines acceptance for v4.2.2. Record observations on
the release PR and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-4.2.2-py3-none-any.whl`, `code_mower-4.2.2.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v4.2.2` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==4.2.2` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v4.2.1 (#1724, `c18ecb5e60b5253fe84da5a140fa4ee0ac0a2fa5`) and these 27
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1725 | `342b48d82094e073f946adf92a24fa8d519833b4` | Retire frozen legacy supervisor modules and schemas |
| #1727 | `d21fb98f79b6df8315b18e9b744ea46740441adf` | Retire frozen legacy `operator_contract_v1` module, schemas, and fixtures |
| #1726 | `c181d4eeb9e70d71e1076d394e1ccc619423a18f` | Retire frozen legacy `operator_store` and `shadow_operator` modules |
| #1728 | `17b3997d9e5c6556278dd99e8a510974747230df` | Decouple `context add` and retire legacy `work-orders` CLI commands |
| #1730 | `65ee77e32a768bf29221b77d5d90e13c5fa09a81` | Delete retired legacy `work_orders` module and tests |
| #1729 | `8b9d7e8865bc555852f914ba10f724a0d968e651` | Add read-only Managed Reviewer `POST /tasks/evaluate-replay` endpoint |
| #1731 | `636e3bb81b2537854a44c3d786589b1fb2361c4a` | Retire legacy `cloud board-snapshot` CLI subcommand and docs (Phase 3 B-Pre2a) |
| #1732 | `95712a629d2b1c12410b76ed8c8f38578bdae728` | Decouple `release_qualify` and `lane_status` from board (Phase 3 B-Pre1) |
| #1734 | `589a5d3d7ba6378cb9a1811879d5f3fcf73d6433` | Prune unreferenced strict-checkout branch from `board_snapshot_upload` (Phase 3 B-Pre2b) |
| #1733 | `1f689fe95b91667c98121a4074c3fbf4462c6e03` | Harden Observe MCP coverage counts, draft/waiting reconciliation, and insights summary |
| #1736 | `ca6a7362168631d0ab0d658c071debb17d77fc31` | Delete retired `board_snapshot_upload` and decouple `cloud_client` from board (Phase 3 B-Pre2c) |
| #1735 | `e8721ccfb0ce207fa946b236cf9f7bfcc8c7fd9c` | Add Agent Coordination Phase 1 core parser, lifecycle reconstructor, and fleet agents registry (AC1) |
| #1737 | `98afbd3cc3afff7e8a8f0292e6c820f531849535` | Decouple 4 retained unit tests from `board` and `board_store` (B-Pre4b) |
| #1738 | `be295b1b29665a430341bf4d28f9ff1e9c266a4a` | Decouple 4 retained unit tests from board modules (B-Pre4a part 1) |
| #1739 | `67a5a27e477dfb7576588230549d854556d9df25` | Decouple `test_adoption_diagnostics` from board modules (B-Pre4a part 2) |
| #1740 | `d22635244df960d8747fce21100cb61d96eef55f` | Retire `board_qualification` CI job and `release.yml` board modules (B-Pre3a) |
| #1741 | `538773d46887fdbde94232187e46f19848d8d81d` | Add read-only `mower_agent_inbox` and `mower_request_status` MCP Observe tools (AC2) |
| #1742 | `defdda81fcc57497198b5447dcb63b75afe868f7` | Delete retired board qualification harness and 5 unit tests (Phase 3 B1) |
| #1743 | `abc8cce06d21d05c1ae297f82ea1f1fbe64c0b42` | Retire active board CLI guidance and runbook markers (Phase 3 B-Pre3b1) |
| #1744 | `e2a20ecade0ea1b7b666e25da5ad337a90c37168` | Retire Step 15 board doctor gate from PyPI runbook (Phase 3 B-Pre3b2 part 1) |
| #1745 | `b0c3b166a5f6bd7069c6d5b972558487fae24b4d` | Retire Step 15 local board restart from PyPI runbook (Phase 3 B-Pre3b2 part 2) |
| #1746 | `d55fd55c60f45b78e072baf3287cb4cb526569af` | Retire remaining active `code-mower board` docs and demo links (Phase 3 B-Pre3b3 part 1) |
| #1747 | `b50fd19f437457f8fdced605df623734775d6522` | Remove `board` subcommand from `cli.py` and retire remaining runtime hints (Phase 3 B-Pre3b3 part 2) |
| #1749 | `6877a4201c2562ffed43bbc419d8a6b11843d1f1` | Decouple `test_release_campaigns` and `classify_ci_scope` from board (Phase 3 B-Pre4c) |
| #1750 | `614938f2bb257a120903360a1281f48c314b6571` | Delete retired `board.py`, `board_service.py`, and their unit tests (Phase 3 B2) |
| #1751 | `f989fe8678c19019b6d162fd295c0258dcae87e3` | Delete final 5 retired `board_*.py` modules and `examples/board-demo` (Phase 3 B3) |
| #1752 | `c347ba45c2bf7ec918f42033723465d52d029a5a` | Resolve `#1748` spend scorecard, zero-count fallback, and safe LaunchAgent cleanup |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, `python -m code_mower.release_readiness --json`, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 4.2.2`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v4.2.1 wheel (`65f66df14ab4e2a0e1b393a115bafd1d21e77e755e5e4558ba161a4b2ee82bc7`, sdist `5c0c30db666e5906e28d68d77c97758655f0810eb74ac09d33cd345bc8461487`) to the retained wheel and rehearse disposable rollback. |
| Release features | Verify Legacy Retirement Phases 1–3 (`tests/test_release_contract.py`, `tests/test_release_hygiene.py`, `tests/test_documented_commands.py`), Agent Coordination Phase 1 (`tests/test_agent_requests.py`, `tests/test_mcp_observe_agent_requests.py`), Managed Reviewer replay endpoint (`tests/test_managed_reviewer_replay.py`, `tests/test_managed_reviewer_server.py`), Observe MCP hardening (`tests/test_mcp_observe_overlap.py`, `tests/test_mcp_observe_tools.py`, `tests/test_mcp_observe_server.py`), and `#1748` productivity/CLI fixes (`tests/test_productivity_report.py`, `tests/test_cli_core_surface.py`). |
| Post-publication fleet | After canonical PyPI publication, Railway Cloud Gate + worker/CLI rollout, and CodeMower.com `release-facts` + `npm run release:parity` sync, verify `code-mower doctor --fleet` (without `--skip-smoke`) passes with `0` failures across all configured worker lanes. |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on the release PR before
publication). Follow the [v4.2.2 runbook](v422-release-runbook.md).
