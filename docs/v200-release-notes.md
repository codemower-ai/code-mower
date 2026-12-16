# Code Mower v2.0.0 Release Notes

Teams can now use the Hosted GitHub App to coordinate reviews without
copying control-plane workflows into each repository. Existing Actions
installations can keep their workflows. The 34 merges covered by #1160 build on
v1.17.0 (#1344, `d325c761c9f49421a63829d3a4ad97da4f61c221`).

## What changed

- **Cloud review coordination.** The optional `active_pr_ops` profile adds
  bounded label and comment operations, webhook metadata and CLI settings
  (#1374, #1375). `IdempotentAuditDispatcher` claims one audit per repository,
  PR, head SHA and lane. The `/audit-verdicts` endpoint verifies submissions.
  The App can notify owners, dispatch fix rounds and evaluate v2 policy
  (#1365, #1366, #1376). Actions-based `local-audit-publication` now uses
  one job and keeps a receipt for each step (#1351).
- **Portable policy.** The [zero-workflow guide](v2-zero-workflow-onboarding.md)
  walks through the six controls in `.code-mower/policy.yml` (`preset`,
  `blocking`, `lanes`, `gate_publisher`, `protected_paths` and `budgets`).
  `doctor` discovers the policy and flags obsolete workflows. The Lever-3
  Actions cost check inspects workflow use. MCP clients can read
  `policy_summary` without changing policy (#1352, #1367, #1369, #1370, #1371).
- **Setup and verification.** `init --v2 --preset team` previews a policy-only
  setup. `--preset` alone includes a thin caller. `upgrade --to-zero-workflow`
  previews removal of obsolete workflows (#1364, #1372). Generated setups
  stop vendoring `decisions.py` and `p2_*.py` (#1361). Two-stage branch
  protection starts with CI. `code-mower smoke` demonstrates a seeded failure,
  a fix and a passing check offline by default (#1356, #1357).
- **Command discovery.** Start with the 11 commands in `--help`. Use
  `--help-all` for integrations and legacy commands. Optional integrations
  load on demand (#1360, #1362).
- **Review authority.** `auto_approve` defaults to off. Opting in evaluates
  low-risk changes against calibration evidence. The App reports eligibility
  as advice. Protected paths still need a human, and independent review
  remains required (#1359, #1368, #1376). `calibration shadow-graduation`
  evaluates Antigravity telemetry without promoting a lane (#1363, #1371).
  Audits preserve macOS Keychain lookup and classify non-timeout exits and
  authentication errors separately (#1354, #1358).
- **Review size.** Preflight warns above 75% of the line limit and blocks
  oversized reviews by default. `agent install-hooks` installs a pre-push
  check (#1378). `preflight --allow-oversized-pr` affects only local review.
  The hosted gate checks explicit line and file limits before dispatch (#1379).
- **Operator fixes.** Waiver previews track the PR head and finding IDs
  incorporate fingerprints (#1347). Managed-template reviews check rollout
  safety and isolate blind reviewers (#1350). Fleet diagnostics handle HTTP
  422 from the organization secrets probe and adjust orphan-scan timeouts
  (#1348). Runner upgrades bypass pip caches and `runners smoke` allows 60
  seconds by default (#1349, #1373). The zero-PAT labeler uses the App and
  REST API, moves `GH_TOKEN` to the apply step and requests
  `pull-requests: write` (#1345, #1355, #1377). The roadmap records the
  v1.17.0 rollout and MCP baseline (#1346).

## Upgrade

After confirming the tag and package on the selected index, upgrade a managed
v1.17.0 installation and verify the executable.

```bash
code-mower self-update --version 2.0.0
hash -r
code-mower --version
code-mower agent sync-rules
```

Expect `code-mower 2.0.0`. For a pinned reinstall, use the
[upgrade guide](upgrade-existing-repo.md). Preview repository changes
separately. Verify the App, independent reviewers and CI before removing
workflows. Keep a single publisher for `code-mower/gate`.

## Qualification boundary

The [qualification contract](v200-qualification.md) binds a fresh install,
upgrade and disposable rollback to the retained artifacts from the reviewed
merge SHA. The v1.17.0 rollback reference uses these SHA-256 digests.

- Wheel `14f7189953415680d52e1d4c6cd5a4de551a63966f33ad83a144593222f384d7`
- Sdist `65d5d0887543b3dd70c805ad1ee4dd8f77b7ce5fc47d5d63245fec647e338432`

Follow the [runbook](v200-release-runbook.md) for owner approval, publication
without rebuilding and independent verification of the public downloads.
