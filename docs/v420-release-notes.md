# Code Mower v4.2.0 Release Notes

Code Mower v4.2.0 ships the Observe-only Cross-Harness MCP Server (`code-mower mcp serve`, `schema_version: "1.0"`) exposing 8 read-only tools across multi-clone workspaces and fleets (`#1691`, `#1693`, `#1696`, `#1701`, `#1704`, `#1706`), adds the OSS dual-vendor `managed_reviewer/` scaffold with API-only ephemeral PR diff collection, OpenAI/Anthropic routing adapters, and HMAC-SHA256 signed evidence envelopes (`#1694`, `#1700`, `#1702`), brings pure-deletion prompt diff summary parity to local `preflight.py` (`#1690`), adds harness-aware Decision Card UX to global `agent sync-rules` and `AGENT_RULES.md` (`#1692`), and locks the MCP v4.2.0–v4.3.0, BYO-Orchestrator, and vendor-independent agent coordination ADRs alongside docs and CODEOWNERS hygiene (`#1684`, `#1685`, `#1686`, `#1687`, `#1688`, `#1689`, `#1707`). These 18 merges build on v4.1.1 (#1683, `281ae0a08c54e54d8e60eee3f4ae9071cdc027c4`).

## What changed

- **Observe-only Cross-Harness MCP Server (`code-mower mcp serve`) (#1691, #1693, #1696, #1701, #1704, #1706):** Wires 8 read-only `schema_version: "1.0"` Observe tools (`mower_context`, `mower_needs_you`, `mower_fleet_prs`, `mower_pr_status`, `mower_check_overlap`, `mower_work_in_progress`, `mower_fleet_health`, `mower_insights`) onto `ReadOnlyMcpServer` with workspace discovery, multi-clone `fleet.json` overlap and cross-repo WIP detection, and fail-closed provenance plus base-ref reviewer eligibility.
- **OSS dual-vendor `managed_reviewer/` scaffold (#1694, #1700, #1702):** Adds an API-only ephemeral PR diff collector (`diff_collector.py`), dual-vendor routing with OpenAI/Anthropic adapters (`routing.py`, `adapters.py`), and HMAC-SHA256 signed evidence envelopes with replay-window verification (`evidence.py`).
- **Local `preflight.py` deletion parity & Decision Card UX (#1690, #1692):** Summarizes pure deleted files within local `preflight.py` prompt diff budgets (`#1690`) and includes harness-aware Decision Card UX in global `agent sync-rules` and `AGENT_RULES.md` (`#1692`).
- **Locked ADRs, roadmap & governance hygiene (#1684, #1685, #1686, #1687, #1688, #1689, #1707):** Locks the MCP Server v4.2.0–v4.3.0 specification (`#1685`), BYO-Orchestrator architecture and `mcp` SDK bounds (`#1686`, `#1689`), and vendor-independent agent coordination protocol ADR (`#1707`); updates `CODEOWNERS` and `docs_only` hygiene CI (`#1687`) and syncs active/supporting docs (`#1684`, `#1688`).

## Upgrade

```bash
code-mower self-update --version 4.2.0 --refresh && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 4.2.0`. See [upgrade guide](https://github.com/codemower-ai/code-mower/blob/v4.2.0/docs/upgrade-existing-repo.md), [qualification](https://github.com/codemower-ai/code-mower/blob/v4.2.0/docs/v420-qualification.md), and [runbook](https://github.com/codemower-ai/code-mower/blob/v4.2.0/docs/v420-release-runbook.md). Rollback v4.1.1: wheel `909035e965d573e5a2ddb23094c5b7e09256078472d269caf81a18ebe28d0af6`, sdist `1816f33c13aefb07eb4b5865738b17cadf2a683a3617ae051ddfa64621de6484`.
