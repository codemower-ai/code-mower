# Code Mower v4.2.2 Release Notes

Code Mower v4.2.2 completes Legacy Retirement Phases 1–3 (`~50,338` net LOC removed across retired supervisor, operator, work-orders, and board modules, CLI commands, CI jobs, tests, and docs in `#1725`, `#1726`, `#1727`, `#1728`, `#1730`, `#1731`, `#1732`, `#1734`, `#1736`, `#1737`, `#1738`, `#1739`, `#1740`, `#1742`, `#1743`, `#1744`, `#1745`, `#1746`, `#1747`, `#1749`, `#1750`, `#1751`), ships Agent Coordination Phase 1 (`agent_requests.py` + read-only `mower_agent_inbox` and `mower_request_status` MCP Observe tools in `#1735`, `#1741`), adds the read-only Managed Reviewer `POST /tasks/evaluate-replay` endpoint (`#1729`), hardens Observe MCP coverage counts, draft/waiting reconciliation, and insights summaries (`#1733`), and resolves `#1748` spend scorecard, zero-count fallback, and safe LaunchAgent cleanup (`#1752`). These 27 merges build on v4.2.1 (#1724, `c18ecb5e60b5253fe84da5a140fa4ee0ac0a2fa5`).

## What changed

- **Legacy Retirement Phases 1–3 (`~50,338` net LOC removed; #1725, #1726, #1727, #1728, #1730, #1731, #1732, #1734, #1736, #1737, #1738, #1739, #1740, #1742, #1743, #1744, #1745, #1746, #1747, #1749, #1750, #1751):** Deletes retired supervisor, `operator_contract_v1`, `operator_store`, `shadow_operator`, `work_orders`, and `board*` modules, schemas, fixtures, `examples/board-demo`, `work-orders`/`board`/`cloud board-snapshot` CLI commands, `board_qualification` CI job, and active board docs while decoupling retained code and unit tests.
- **Agent Coordination Phase 1 (`agent_requests.py` & MCP Observe tools; #1735, #1741):** Adds the core request parser, lifecycle reconstructor, and fleet agents registry (`agent_requests.py`; AC1) and exposes read-only `mower_agent_inbox` and `mower_request_status` tools on the Observe MCP server (`mcp_observe_agent_requests.py`; AC2).
- **Managed Reviewer replay endpoint & Observe MCP hardening (#1729, #1733):** Adds read-only `POST /tasks/evaluate-replay` to `managed_reviewer/server.py` (`#1729`) and hardens Observe MCP coverage counts, draft/waiting reconciliation, and insights summaries (`#1733`).
- **Spend scorecard, zero-count fallback & safe LaunchAgent cleanup (#1752, closes #1748):** Fixes spend scorecard aggregation, zero-count fallback handling, and safe LaunchAgent cleanup in `productivity_report.py` and `cli.py`.

## Upgrade

If you previously installed a persistent macOS Board LaunchAgent on `v4.2.1` or earlier, stop and uninstall it before upgrading (or after upgrading, unload `gui/$(id -u)/ai.codemower.board.<PORT>` with `launchctl bootout` and remove `~/Library/LaunchAgents/ai.codemower.board.<PORT>.plist`; `code-mower board` is retired in `v4.2.2` — see [board service lifecycle](https://github.com/codemower-ai/code-mower/blob/v4.2.2/docs/board-service-lifecycle.md)).

```bash
code-mower self-update --version 4.2.2 --refresh && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 4.2.2`. See [upgrade guide](https://github.com/codemower-ai/code-mower/blob/v4.2.2/docs/upgrade-existing-repo.md), [qualification](https://github.com/codemower-ai/code-mower/blob/v4.2.2/docs/v422-qualification.md), and [runbook](https://github.com/codemower-ai/code-mower/blob/v4.2.2/docs/v422-release-runbook.md). Rollback v4.2.1: wheel `65f66df14ab4e2a0e1b393a115bafd1d21e77e755e5e4558ba161a4b2ee82bc7`, sdist `5c0c30db666e5906e28d68d77c97758655f0810eb74ac09d33cd345bc8461487`.
