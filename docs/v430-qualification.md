# v4.3.0 qualification contract and evidence matrix

This immutable contract defines acceptance for v4.3.0. Record observations on
the release PR and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-4.3.0-py3-none-any.whl`, `code_mower-4.3.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v4.3.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==4.3.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v4.2.2 (#1753, `4e3703cba272b9d1deb20301e2c87810c00575b3`) and these 9
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1754 | `bea8030ecc862890715450d7b94a1dbce1fd9ea8` | Add vendor-independent `cm-claim/<task-id>` refs and `code-mower claim` CLI helper |
| #1755 | `7754104da6bf1ef92bb99aa4f3763ceb08921316` | Prioritize open inbox threads, add cursor/diagnostics, and clarify empty overlap |
| #1757 | `b79d44e34bec071947f3c6a93a9f49251711ff63` | Add preview-by-default `code-mower agent-request` coordination helpers (Phase 2 Slice 2) |
| #1760 | `2cac0f351a85e9afcc29e826f042c23d6e38852c` | Follow-up hardening for claim-refs branch/commit checks, supersede gates, and prose dedup |
| #1761 | `2574b862493d51ba79df6f48f01030bf44b786e4` | Suppress stale `cm-claim` warnings in `mower_work_in_progress` when paired vendor branch is active |
| #1763 | `54473ff994a11465b885e14d28ecd99bc94c9170` | Retire Step 16 `cloud board-snapshot` readiness checks and tests (part 1) |
| #1764 | `ccd30d795b65d1097eac0b438ad2da5209d74200` | Remove retired Step 16 `cloud board-snapshot` section from PyPI runbook (part 2) |
| #1762 | `ed964f1a5c4f0d6c35bcc233233bf3d40b4e0d3a` | Add transient-vs-stalled request escalation heuristics in Observe MCP |
| #1766 | `084fbd5997ed4bec72d92856b043fde76abd4e8a` | Polish gate owner-hold wording and audit rerun ordering (closes `#1765`) |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, `python -m code_mower.release_readiness --json`, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 4.3.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v4.2.2 wheel (`ea98db36fdf5c14005af75e4b11539b4865787bc01b82a02ffa656f647225976`, sdist `1cea3163ec82ffecc22f75ccf17c9c6a25011e8af5a07c49b1e3bb0751e937a6`) to the retained wheel and rehearse disposable rollback. |
| Release features | Verify Agent Coordination Phase 2 claim refs (`tests/test_claim_refs.py`), `code-mower agent-request` helpers (`tests/test_agent_request_cli.py`), Observe MCP inbox, overlap, stale-claim suppression, and transient-vs-stalled escalation (`tests/test_mcp_observe_agent_requests.py`, `tests/test_mcp_observe_overlap.py`, `tests/test_mcp_observe_tools.py`), and release-readiness cleanup (`tests/test_release_hygiene_docs_and_cli.py`, `tests/test_release_contract.py`, `tests/test_release_hygiene.py`, `tests/test_render_release_drift.py`). |
| Post-publication fleet | After canonical PyPI publication, Railway Cloud Gate + worker/CLI rollout, and CodeMower.com `release-facts` + `npm run release:parity` sync, verify `code-mower doctor --fleet` (without `--skip-smoke`) passes with `0` failures across all configured worker lanes. |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on the release PR before
publication). Follow the [v4.3.0 runbook](v430-release-runbook.md).
