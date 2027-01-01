# v4.2.1 qualification contract and evidence matrix

This immutable contract defines acceptance for v4.2.1. Record observations on
the release PR and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-4.2.1-py3-none-any.whl`, `code_mower-4.2.1.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v4.2.1` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==4.2.1` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v4.2.0 (#1709, `96b6aff222b33fb660b115b60934148358b1f438`) and these 14
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1710 | `899d51f91f63d9c6fefd9f6022fff67d7237d6e5` | Lock owner-approved agent coordination ADR decisions |
| #1711 | `2245a22d81fe597cf2eef258f6e3e09e03d1a6c9` | Sync post-v4.2.0 deployment posture, roadmap, and MCP ADR status |
| #1712 | `4c16183fc9c1cfffa475c9d01f7b2a10a17838c1` | Record T3 roadmap refinements and v4.3.0 claim-ref amendment |
| #1713 | `d8ba1ee6969424c88c94c7e4c4db519d5a2ddb49` | Harden trust-invariant P1 audit rubric and release-renderer pin hygiene |
| #1714 | `744f4191816f2f7c67109cb3f101078723ceb8cd` | Harden worktree resolution, PEM redaction, roots refresh, and `openWorldHint` (`#1695`, `#1698`) |
| #1716 | `38c1f3c3264a787c1291599f8760eef5ee9aeb03` | Harden Observe tools gate trust, exact-HEAD check runs, and Cloud Gate findings (`#1697`) |
| #1715 | `ab29e915eabe1de1750cf447058c874efc1e3a59` | Harden Observe MCP overlap detection and self-identity (`#1703`) |
| #1717 | `5eeb7bfda0da0cfcc1ae11f540973201c631cc8f` | Harden custom lane identities, legacy trailer aliases, and stacked-base test (`#1699`) |
| #1718 | `11db04f570af4492ebbcef1d2dc313eab169e72d` | Add stateless Managed Reviewer Cloud Run HTTP server and Dockerfile |
| #1720 | `4ee8bcd4de2dbc1a978ca90fec4974d089f9d39e` | Decouple context router and prepare from `work_orders` via `context_work_order.py` (Phase 0 D3) |
| #1721 | `7ac9aa48879ea04301deebd3acace301a5aa2d40` | Harden Observe MCP WIP reservation detection and relative worktree checks (`#1705`) |
| #1722 | `f0fc316bdcd343f35e10523831d1642ce5ef507a` | Enforce `origin/HEAD` policy resolution and git discovery containment (`#1699`) |
| #1719 | `5c3139d019b6f5dc9c644df73528b6664d7e419e` | Decouple retained modules from frozen legacy modules (Phase 0 D1+D2) |
| #1723 | `e0a2acf174f50eb5a31d22574a3ff66fc08d55f4` | Lock owner-confirmed v4.3.0 claim-ref amendment |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, `python -m code_mower.release_readiness --json`, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 4.2.1`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v4.2.0 wheel (`076180b37c63962187a335316857f760a9f3335bb160137ed580d3931b74fc8b`, sdist `4abfa5bba51ec2f92660b9f261f11984f2080d1bf7c7b81e24502b555e053a89`) to the retained wheel and rehearse disposable rollback. |
| Release features | Verify all 22 P2 hardening fixes (`tests/test_mcp_observe_workspace.py`, `tests/test_mcp_observe_provenance.py`, `tests/test_mcp_observe_overlap.py`, `tests/test_mcp_observe_tools.py`, `tests/test_mcp_observe_server.py`, `tests/test_managed_reviewer_diff.py`), the 7-invariant P1 audit rubric and `SECURITY.md`/`v2-zero-workflow-onboarding.md` renderer coverage (`tests/test_prompts.py`, `tests/test_render_release_drift.py`), the stateless Managed Reviewer HTTP server (`tests/test_managed_reviewer_server.py`), and Phase 0 legacy decoupling (`tests/test_context_decoupling.py`, `tests/test_builder_runs.py`, `tests/test_productivity_report.py`, `tests/test_control_surface_summary.py`). |
| Post-publication fleet | After canonical PyPI publication, Railway Cloud Gate + worker/CLI rollout, and CodeMower.com `release-facts` + `npm run release:parity` sync, verify `code-mower doctor --fleet` (without `--skip-smoke`) passes with `0` failures across all configured worker lanes. |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on the release PR before
publication). Follow the [v4.2.1 runbook](v421-release-runbook.md).
