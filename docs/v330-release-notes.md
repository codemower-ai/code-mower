# Code Mower v3.3.0 Release Notes

Code Mower v3.3.0 delivers preset-aware `p2_round_limit` defaults and 3-round single-lane P2 convergence, unified `--worker-host` / `fleet.json:worker_host` fleet configuration, bounded PEP 691 PyPI propagation retry and `--refresh` in `self-update`, targeted per-branch closed-PR lookup in `doctor --fleet`, automated active-doc version-pin rendering, 900s Antigravity preflight timeouts, doctor probe trust hardening, incremental decomposition of `reconciler.py` and `doctor_fleet.py`, and all 6 v3.2.0 graduated P2 follow-ups. These 14 merges (#1545) build on v3.2.0 (#1542, `f77f6d238403bdc4280876374a78d6acee8c8a84`).

## What changed

- **Velocity & P2 convergence (#1548, #1549):** Tunes preset-aware `p2_round_limit` defaults (`solo`: `3`, `team`: `4`, `regulated`: `6`) and adds fail-closed 3-round single-lane P2 convergence once `P0=0, P1=0` and independent peer lanes pass (#1549); defaults Antigravity preflight lane timeouts to `900s` with actionable `--timeout` error hints (#1548).
- **Unified Day-2 fleet UX & self-update resilience (#1551, #1554, #1560):** Adds `--worker-host` and `fleet.json:worker_host` across `fleet init-config` and `doctor --fleet` (#1560); adds `--refresh`, `pip --no-cache-dir`, and bounded PEP 691 PyPI simple-index propagation retry to `code-mower self-update` (#1551); replaces the noisy 500-PR closed-branch scan cap in `doctor_fleet` with targeted per-branch PR lookup (#1554).
- **Release rendering, decomposition & probe trust hardening (#1543, #1544, #1547, #1553, #1556, #1561):** Extends `scripts/render_release.py` to synchronize active canonical doc version pins automatically (#1547); extracts `github_app/coordination.py` from `reconciler.py` (#1553) and `fleet_web_metadata.py` from `doctor_fleet.py` (#1561); hardens legacy `doctor --probe-runtime` and runner CLI auth probes to trust only built-in probe inputs and allowlisted endpoints/PATH (#1544, #1556); aligns active docs with `v3.2.0` (#1543).
- **v3.2.0 graduated P2 follow-ups (#1546, #1550, #1555):** Resolves all 6 tracked `v3.2.0` graduated P2 issues across worker upgrade and fleet verification (`#1508`, `#1529`, `#1541` in #1546), reconciler stewarding (`#1520`, `#1531` in #1550), and `doctor_fleet` shell heredoc/`tee` fd scanning (`#1494` in #1555).

## Upgrade

```bash
code-mower self-update --version 3.3.0 && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 3.3.0`. See [upgrade guide](upgrade-existing-repo.md), [qualification](v330-qualification.md), and [runbook](v330-release-runbook.md). Rollback v3.2.0: wheel `770f0855e7a88bc5fb615b122143675f671ff6a77c3530d43c571114273f38c6`, sdist `f81139b55ffc8ffc309cb3739f42a37cc6c4e971e05837b22130af8660ab2b66`.
