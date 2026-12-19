# Code Mower v2.1.0 Release Notes

Code Mower v2.1.0 activates the Hosted Cloud Gate `active_pr_ops` hybrid
zero-workflow migration path, calibrates cross-vendor reviewer recall parity
to promote `antigravity_cli` as an opt-in 3rd merge-authority peer lane, and
defaults `code-mower init` to `.code-mower/policy.yml`. The 15 merges covered
by #1384 build on v2.0.0 (#1382, `aaafa18344219938850a539f5698a415b860a22c`).

## What changed

- **Live Lever-3 Hosted Cloud Gate (`active_pr_ops`) and hybrid zero-workflow migration.**
  `PROFILE_ACTIVE_PR_OPS` requires `pull_requests: write` alongside
  `issues: write` while keeping `contents`, `workflows`, and `administration`
  forbidden and merge authority disabled (#1400). `doctor --fleet` adds GitHub
  App permission introspection (`fleet.cloud_gate.app_permissions`), 30-day
  `CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT` pre-expiry warnings
  (`fleet.claude_oauth_expiry`), and linear-time JS release-facts export
  parsing (#1329, #1388). `code-mower upgrade --to-zero-workflow --keep-local-cli-audits`
  retires obsolete GitHub-hosted control-plane workflows while retaining
  `local-cli-audit.yml`, `local-audit-request.yml`, and
  `local-audit-publication.yml` for self-hosted local-CLI runners (#1397).
- **Reviewer-recall parity and calibrated Antigravity 3rd merge-authority lane.**
  Expanded the seeded-defect benchmark corpus to 51 cases (`35` P0/P1
  regressions, `1` P2, `15` clean controls) with exact `Fraction`-based
  `calibration_parity_passed()` (`>=80%` P0/P1 recall, `<5%` clean-control FPR,
  `0` incomplete verdicts; #1387, #1392). Calibrated the base audit rubric,
  Codex anti-ratchet guidance, Claude `--effort high` multi-file checklist, and
  Antigravity diff-context handling (`0.0%` Codex FPR, `100%` Claude P0/P1
  recall / `0%` FPR, `35/35` Antigravity P0/P1 recall / `0/15` FPR; #1396).
  Wired attested local-CLI execution, default-branch publication, and Cloud Gate
  extraction for `antigravity_cli` (#1399), then promoted `antigravity_cli` to
  calibrated opt-in `merge_authority: true` (`"antigravity-reviewer-v210"`,
  fail-closed `provider_capabilities.normalize_lane`, `review_hygiene`, and
  `pr_ops` dispatch; #1401).
- **v2-by-default onboarding, cloud policy sync, and fleet operations.**
  Bare `code-mower init` defaults to `.code-mower/policy.yml` (`--legacy-v1`
  fallback) and leads help text with `<5 min` cold onboarding (`replay --last 5`
  -> `init --apply` -> `smoke`; #1393). Added `code-mower policy sync-cloud`
  with full `pr_ops_config` and `builder_identity` projection parity (#1390),
  `code-mower runners sync-env [--host]` for mode-`0600`
  `~/.config/code-mower/runner-shared.env` propagation (#1389), bounded 1x
  transient infra retry (`CODE_MOWER_AUDIT_INFRA_RETRIES`, default `1`, clamped
  `0..2`; #1391), daily transition-only `code-mower fleet heartbeat` (#1394),
  automatic `tools/code_mower_standalone_pin.env` and `builder:antigravity`
  sync in `fleet upgrade` and `upgrade` (#1395), and the recorded v2.0.0
  published baseline (#1385).

## Upgrade

After confirming the tag and package on the selected index, upgrade a managed
v2.0.0 installation and verify the executable.

```bash
code-mower self-update --version 2.1.0
hash -r
code-mower --version
code-mower agent sync-rules
```

Expect `code-mower 2.1.0`. Follow the [upgrade guide](upgrade-existing-repo.md)
and [qualification contract](v210-qualification.md). The v2.0.0 rollback
reference uses wheel `3e69a0243b22afdcf1330b32e33b8b8282809c49de80689a5547dee852acf36c`
and sdist `ea716fe4458b18c431ca10268215ac048dc2c4308b259a2ac3814aadbb99412e`.
Follow the [runbook](v210-release-runbook.md) for owner approval and publication.
