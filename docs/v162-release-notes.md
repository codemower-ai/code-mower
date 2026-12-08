# Code Mower v1.6.2 Release Notes

v1.6.2 is a focused workflow, audit, Antigravity orchestrator, and
release-binding reliability patch. It consolidates the post-v1.6.1 workflow
reliability fixes, first-class owner-directed Antigravity orchestrator support,
doctor and contextual Codex audit fixes, hardened release-event candidate
binding, and gate/labeler rate-limit and concurrency protection. It does not
expand the v1.6.0/v1.6.1 privacy, Slack, Board, Graphify, or hosted-service
boundaries.

## What changed

- **Local audit publication and gate workflow reliability (#1128, #1130–#1134, #1137–#1141).**
  `local-audit-publication.yml` scopes concurrency per artifact digest so
  concurrent lane publications do not cancel each other; `code-mower-gate.yml`
  paginates remaining PR label lookups and recomputes on `CODE_MOWER_DECISION`
  comments; `clear-stale` dispatches local review after requeue; `local-cli-audit.yml`
  dispatches gate recomputation from an `always()` finalizer; and `gate-health`
  defaults to an hourly schedule.
- **Gate and labeler rate-limit + concurrency hardening (#1153, #1154).**
  `github_actions_comment_attested()` locally short-circuits stale-SHA, wrong-PR,
  and untrusted publication or direct audit comments before issuing GitHub REST
  lookups; `trailer_comment_labeler` deduplicates per-pass lookups via
  `GitHubActionsAttestationCache` with a fresh final-reconciliation cache and
  preserves superseding current-head verdicts on delayed stale events; and
  `code-mower-gate.yml` isolates job concurrency across disjoint head- and
  type-namespaced groups without evicting stale `gate:override` cleanup.
- **First-class owner-directed Antigravity orchestrator support (#1135).**
  Antigravity is supported as an owner-directed orchestrator (`builder:antigravity`
  lineage, `antigravity/` branch prefix, and `CODE_MOWER_BUILDER:antigravity`
  attribution) while preserving independent cross-vendor Codex and Claude review.
- **Doctor, Codex contextual audit, and Python 3.14 HTTP cleanup (#1136, #1142, #1150).**
  `doctor` passes repository configuration to `lane_transport()` so `owner_override`
  and transport resolution match live behavior; contextual `codex exec -` reviews
  annotate 1-based diff line numbers so findings bind to real lines; and
  `github_request()` closes `urllib.error.HTTPError` responses to eliminate Python
  3.14 `ResourceWarning` leaks.
- **Hardened release-event candidate binding (#1125, #1148).**
  Release-event runs derive the unique attempt-1 successful `release-candidate.yml`
  run for the validated release commit SHA via paginated
  `scripts/release_candidate.py resolve-run` (verifying `total_count` pagination
  completeness) rather than reading a mutable cross-release repository variable.
- **Accepted v1.7 Operator re-scope ADR and v2 strategy synthesis (#1126, #1143, #1144, #1146, #1149, #1155).**
  Recorded the accepted `#1096` re-scope ADR (`docs/adr-1096-operator-rescope.md`)
  and refreshed `docs/current-state-and-roadmap.md` and
  `docs/v2-strategy-synthesis.md`.

## Upgrade

After publication, upgrade one stable tool environment and verify it:

```bash
uv tool install --python 3.12 --reinstall --refresh-package code-mower \
  code-mower==1.6.2
code-mower --version
code-mower doctor --adoption --repo OWNER/REPO --concise
```

Existing repositories should preview setup drift before applying generated
workflow updates. Auto-merge remains off until the repository owner adds the
configured label to a PR.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.6.1 upgrade and disposable rollback, workflow and gate
concurrency/rate-limit regression coverage, Antigravity orchestrator lineage,
contextual Codex diff-line annotation, release-event `resolve-run` binding,
independent exact-head review, publication without rebuilding, and canonical
reinstall. See the [v1.6.2 qualification contract](v162-qualification.md).
