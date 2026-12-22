# Code Mower v3.0.0 Release Notes

Code Mower v3.0.0 is the Pure Cloud Gate major release: it removes legacy v1
Actions audit modules, templates, wrappers, `POST /policy-sync`, and
`migration_mirror`, standardizing on `.code-mower/policy.yml`, Hosted Cloud
Gate, and `code-mower worker`. These 20 merges (#1441) build on v2.3.0 (#1438,
`aea8b50ba927c4b745de4bbc84c778c7231fae54`).

## Breaking changes

- **Legacy v1 Actions removed (#1459, #1462):** Deleted legacy v1 Actions audit
  modules, templates, wrappers, and dead tests (-43,166 LOC); migrated this repo
  to `.code-mower/policy.yml` (`preset: solo`) and deleted 14 legacy workflows.
- **Retired `/policy-sync` & `migration_mirror` (#1448, #1452, #1453):** Removed
  `POST /policy-sync`, `REPO_POLICIES_JSON`, `sync-cloud`, `policy_sync`, and
  `migration_mirror`; Cloud Gate reads `.code-mower/policy.yml` directly.

## What changed

- **1-click App & worker hardening (#1442, #1456, #1460):** Added `code-mower app create`
  and first-time `worker pair` bootstrap (#1442); behind-main ancestor base-SHA
  handling and trusted base-tip policy reads (#1456); worker control-plane
  status checks and active-doc drift guard in `render_release.py --check` (#1460).
- **Check Run parity & Cloud Gate autonomy (#1444, #1445, #1454, #1457):** Check
  Run waiver/P2 parity, sanitized fix hints, `solo`/`team` structured findings
  defaults (#1444); native `.code-mower/policy.yml` in `preflight` and clean
  `doctor --fleet` hybrid detection (#1445); solo-founder org `preset: solo`
  overrides (#1457); auto-filed P2 follow-up issues (#1454).
- **Fast CI & test decoupling (#1439, #1440, #1447, #1449, #1450, #1451, #1455, #1463):**
  CI scope `--all-outputs` and `--exclude-prefix` (#1455), `release_metadata`
  test parameterization (#1463), legacy-file test decoupling (#1447, #1449, #1451),
  parallel test speedups (#1450), and v2.3.0 doc alignment (#1439, #1440).

## Upgrade

```bash
code-mower self-update --version 3.0.0 && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 3.0.0`. See [upgrade guide](upgrade-existing-repo.md),
[qualification](v300-qualification.md), and [runbook](v300-release-runbook.md).
Rollback v2.3.0: wheel `c52e63fa58fc7bf2b110cf3131022cbfb1f95bd4b05b3d1903a3228bbdd9b468`,
sdist `51eb412847e0477c9e70f05362d40042c01cb180951bd80ec05a9c2c047a6d32`.
