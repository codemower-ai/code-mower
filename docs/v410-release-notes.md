# Code Mower v4.1.0 Release Notes

Code Mower v4.1.0 completes the zero-legacy v4.1 codebase purge (`~38,250` net LOC removed across purge waves `#1671`/`#1673`/`#1674`/`#1675`; `~37,166` net LOC removed overall since v4.0.0), adds zero-config owner-wildcard allowlists (`owner/*`, `codemower-ai/*`) with poll-loop `ContractError` isolation, ships an optional `ci_required: false` policy knob and `code-mower init` starter CI workflow offer, adds an authenticated S2S `POST /internal/decisions` endpoint for 1-click web approvals/waivers, hardens large-repo bare mirror cloning and `/api/ingest` 12-key receipt verification, and cleans up `upgrade --fleet` `PATH` shadowing checks, `preset: solo` defaults, and retired workflows. These 17 merges build on v4.0.0 (#1657, `f9eec70d8ba790604cb1ab414cac65604a357482`).

## What changed

- **Zero-legacy v4.1 purge & `fleet_exec` consolidation (#1666, #1669, #1670, #1671, #1673, #1674, #1675):** Extracts shared execution, secret-env atomic I/O, plist, SSH, probe, and smoke helpers into `fleet_exec.py`, then deletes legacy `tools/` mirrors and `templates/lanes/` (`#1671`), self-hosted Actions `runners.py` and its CLI subcommand (`#1674`), legacy `doctor_checks/github_actions*`, `self_hosted_runner.py`, and v1 `adoption.py` checks (`#1673`), and legacy `migration.py`, `package*.py`, and `code-mower-package-manifest.json` while promoting standalone `python -m code_mower.release_readiness` and `provider_templates.py` (`#1675`).
- **Owner-wildcard allowlists, S2S web decisions & `ci_required` policy knob (#1663, #1667, #1668):** Supports zero-config `owner/*` allowlists in Cloud Gate while isolating per-repo poll-loop `ContractError` failures (`#1663`), adds the authenticated S2S `POST /internal/decisions` endpoint for 1-click web owner approvals/waivers (`#1668`), and adds an optional `ci_required: false` policy knob plus missing-CI warning and starter workflow offer in `code-mower init` (`#1667`).
- **Mirror resilience, telemetry contract & fleet hygiene (#1626, #1658, #1659, #1660, #1661, #1662, #1664):** Hardens large-repo bare mirror cloning (600s timeout, atomic temp staging, corrupt-mirror cleanup) and pins the `/api/ingest` 12-key receipt contract (`#1662`), fixes Cloud Gate telemetry ingest ack and `#1652` config bugs (`#1659`), adds `PATH` CLI shadowing verification to `upgrade --fleet` and cleans up v4 rules wording (`#1661`), drops explicit `p2_round_limit` overrides in favor of `preset: solo`'s `2` default and retires `calibration-bench.yml` and `antigravity-shadow-audit.yml` (`#1660`, `#1664`), bumps the optional `coworker` `mcp` bound (`#1626`), and syncs v4.0.0 architecture/roadmap docs (`#1658`).

## Upgrade

```bash
code-mower self-update --version 4.1.0 --refresh && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 4.1.0`. See [upgrade guide](https://github.com/codemower-ai/code-mower/blob/v4.1.0/docs/upgrade-existing-repo.md), [qualification](https://github.com/codemower-ai/code-mower/blob/v4.1.0/docs/v410-qualification.md), and [runbook](https://github.com/codemower-ai/code-mower/blob/v4.1.0/docs/v410-release-runbook.md). Rollback v4.0.0: wheel `5437930e25bd8bb212b164639e55cbe10485ff52ddde6a10aa7acc9fe6496dfb`, sdist `a00a9dfc9bf2a0b9ee26a1435a15f7c430f4e364018599aa1baa2584534495fe`.
