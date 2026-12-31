# v4.2.0 qualification contract and evidence matrix

This immutable contract defines acceptance for v4.2.0. Record observations on
the release PR and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-4.2.0-py3-none-any.whl`, `code_mower-4.2.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v4.2.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==4.2.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v4.1.1 (#1683, `281ae0a08c54e54d8e60eee3f4ae9071cdc027c4`) and these 18
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1684 | `17e1d4eeae7e24b8a829eb71d6c340cb88426788` | Sync v4.1.1 live posture and add v4.2.0 cross-harness MCP server roadmap |
| #1685 | `d0eff53c69d34e0a6523a45487734eef96d6eaa3` | Lock Code Mower MCP Server v4.2.0–v4.3.0 specification ADR |
| #1686 | `679db9979121caa62458bd09b6669cc121050cc3` | Incorporate BYO-Orchestrator architecture and reconcile MCP roadmap |
| #1688 | `dc1c34772a16660f4e2f5e651cad9ded3dbf1fd1` | Update supporting docs for v4.1.1 Cloud Gate and retired commands |
| #1689 | `d5336412b20f3fa2f77136c0ae04094bea1b1634` | Fix canonical doc drift, lock BYO-Orchestrator decisions, and align `mcp` SDK range |
| #1687 | `f56afa7edc08263d242bde4abc33d6c61d463cbb` | Update `CODEOWNERS` for `.code-mower` and `docs/SECURITY.md`, restore split hygiene tests in `docs_only` CI |
| #1690 | `d3eac05e7c6f058252c99ac900ba9533c062f0a9` | Summarize pure deleted files within local `preflight.py` prompt diff budget |
| #1692 | `63d76dcd0654341ff56629409266f9a312bbd903` | Include harness-aware Decision Card UX in global `agent sync-rules` and `AGENT_RULES.md` |
| #1691 | `d3a18928b6dc5560d73fb17732f6f947a53ed594` | Observe MCP workspace discovery and multi-clone `fleet.json` registry |
| #1693 | `4c4969e4227955e84281cc112fe90bb181d5921a` | Add read-only Observe MCP tool engines for v4.2.0 |
| #1694 | `01cdd77d636e10f3047cb9d2476752240a3b10ad` | Add API-only ephemeral PR diff collector in `managed_reviewer/` |
| #1696 | `4c353ccb721675347d453b2fc2d360be4a3b094e` | Observe MCP fail-closed provenance and base-ref reviewer eligibility |
| #1700 | `c5910d52fdea12b65cb43fb25f072ad7feec36f1` | Add dual-vendor routing and OpenAI/Anthropic adapters in `managed_reviewer/` |
| #1701 | `90c187d7757cfdbf23f802741db6d045701bfb5e` | Observe MCP multi-clone overlap detection (`check_overlap`) |
| #1702 | `02f0ae4b573498145cb58dc007c771e0dbaf6df4` | Add HMAC-SHA256 signed evidence envelopes with replay window in `managed_reviewer/` |
| #1704 | `933d0d0ee3721bc3b23e101eb63317fcd8756e2c` | Observe MCP cross-repo work-in-progress inventory (`collect_work_in_progress`) |
| #1707 | `fec4f33c4edbe28f3369d6933ef5689a189a75f5` | Add ADR for vendor-independent agent coordination protocol |
| #1706 | `b160752c522ada873ac2e5cf2fcddf11851d3628` | Wire 8 v4.2.0 Observe-only MCP tools onto `ReadOnlyMcpServer` |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, `python -m code_mower.release_readiness --json`, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 4.2.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v4.1.1 wheel (`909035e965d573e5a2ddb23094c5b7e09256078472d269caf81a18ebe28d0af6`, sdist `1816f33c13aefb07eb4b5865738b17cadf2a683a3617ae051ddfa64621de6484`) to the retained wheel and rehearse disposable rollback. |
| Release features | Verify the 8 Observe-only MCP tools, workspace/fleet registry, fail-closed provenance, multi-clone overlap, and WIP inventory (`tests/test_mcp_observe_workspace.py`, `tests/test_mcp_observe_provenance.py`, `tests/test_mcp_observe_overlap.py`, `tests/test_mcp_observe_tools.py`, `tests/test_mcp_observe_server.py`), the `managed_reviewer/` ephemeral diff collector, dual-vendor routing/adapters, and HMAC-SHA256 evidence envelopes (`tests/test_managed_reviewer_diff.py`, `tests/test_managed_reviewer_adapters.py`, `tests/test_managed_reviewer_evidence.py`), local `preflight.py` pure-deletion summaries (`tests/test_preflight_deletion_summary.py`, `tests/test_preflight.py`), and Decision Card UX rule sync (`tests/test_agent_sync_rules.py`, `tests/test_agent_rules.py`). |
| MCP Observe pilot & T3 Code | Verify [MCP Server ADR](adr-mcp-server.md) Section 5 acceptance against the candidate wheel: (1) T3 Code interoperability — Codex and Claude sessions in T3 Code connect cleanly to `code-mower mcp serve` over stdio via global and per-project configs; (2) live multi-clone pilot with `~/.config/code-mower/fleet.json` clones, git worktrees, and open PRs exercising `mower_check_overlap` in `planned`, `working_tree`, `branch`, and `auto` modes; (3) incomplete-coverage fail-safe (`coverage.complete == false` suppresses all-clear), conflicting-provenance fail-closed, stale-`HEAD` evidence rejection, zero paid model calls, zero governance mutations (`tools/list` exposes no mutating tools; `next_action` URLs are passive), and graceful offline local fallback. |
| Post-publication fleet | After canonical PyPI publication, Railway Cloud Gate + worker/CLI rollout, and CodeMower.com `release-facts` + `npm run release:parity` sync, verify `code-mower doctor --fleet` (without `--skip-smoke`) passes with `0` failures across all configured worker lanes. |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on the release PR before
publication). Follow the [v4.2.0 runbook](v420-release-runbook.md).
