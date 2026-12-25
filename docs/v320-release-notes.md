# Code Mower v3.2.0 Release Notes

Code Mower v3.2.0 delivers threat-model-aware audits (`docs/SECURITY.md` default-branch injection + `init` tier templates), opt-in PR stewarding (rolling CI-failure comments, conflict-free behind-base branch auto-update, and versioned SQLite policy-projection caching), effort-tiered audit routing (`low`/`medium`/`high`), one-command Day-2 fleet upgrades (`code-mower upgrade --fleet`, closing #1458), and graduated v3.1.0 P2 hardening. These 23 merges (#1485) build on v3.1.0 (#1483, `f0f840763c1f4de05d3de102f63a0ca649dfc899`).

## What changed

- **Threat-model-aware audits (#1484, #1489, #1490):** Loads `docs/SECURITY.md` (`<= 8 KB`) strictly from the repository default branch (never the unmerged PR head) into `codex`, `claude`, `antigravity`, and `preflight` prompts (#1489); scaffolds tier-appropriate `docs/SECURITY.md` templates in `code-mower init` (#1490); adds `docs/SECURITY.md` and `.agents/skills/verify/SKILL.md` (#1484).
- **PR stewarding loop & SQLite cache versioning (#1502, #1505, #1516, #1517, #1523, #1528):** Bumps SQLite auto-read policy cache versioning so newly added policy fields activate immediately on upgrade (#1502); adds opt-in `steward` policy schema and planners (#1505), durable CI-comment claim store and snapshot-driven rolling CI-failure comments (#1516, #1517), and durable fail-closed behind-base PR branch auto-update in the Cloud Gate reconciler (#1523, #1528).
- **Effort-tiered audits (#1500, #1503):** Classifies touched PR paths into `low` / `medium` / `high` reasoning effort tiers from `.code-mower/policy.yml` and wires effort routing across `codex`, `claude`, `antigravity`, `preflight`, and `worker`.
- **Day-2 fleet upgrades & v3.1.0 P2 carry-overs (#1487, #1488, #1492, #1496, #1506, #1510, #1518, #1526, #1527, #1534, #1537, #1540):** Ships `code-mower upgrade --fleet` (Cloud Gate `/readyz` verification, local CLI self-update with under-lock PyPI revalidation and local-worker guard, CAS-protected drained SSH worker upgrades, and installed-CLI `doctor --fleet` verification — closing #1458), plus resolves v3.1.0 graduated P2 follow-ups (#1473, #1474, #1477, #1478) and `doctor_fleet` `worker_host` isolation (#1510).

## Upgrade

```bash
code-mower self-update --version 3.2.0 && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 3.2.0`. See [upgrade guide](upgrade-existing-repo.md), [qualification](v320-qualification.md), and [runbook](v320-release-runbook.md). Rollback v3.1.0: wheel `446c29c0708ceec4589491dc2a0373df0a1e4e71ad4f8e3ced00a7f0faa554ca`, sdist `ccebe716f144257fdf6085c8054f5c13659e9ce1f82ea4fee0868a59cc207a19`.
