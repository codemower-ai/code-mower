# Code Mower v2.3.0 Release Notes

Code Mower v2.3.0 completes the zero-friction Hosted Cloud Gate and worker
onboarding loop: multi-installation GitHub App support, automatic
`.code-mower/policy.yml` reading with SQLite caching and push-webhook
invalidation (retiring `POST /policy-sync`), short-lived per-lease read-only
worker clone tokens, opt-in Cloud Gate squash auto-merge for non-protected PRs,
`code-mower worker pair` control-plane handshakes, and sanitized structured
findings in blocked `code-mower/audit/<lane>` Check Runs. It also adds
conditional multi-workflow CI discovery for the P2 cap (#1284), zero-workflow
Cloud Gate recognition in `doctor --fleet`, headless macOS LaunchAgent and
`UV_NO_CACHE` hygiene, transient comment-pagination drift retry in gate
evaluation, and CI hardening across docs-only fast paths, Playwright setup, and
offline `calibration bench` verification. The 17 merges covered by #1420 build
on v2.2.0 (#1418, `4820e59f0f52025ab45f8cb1622d8156dcbed0a9`).

## What changed

- **Multi-installation Cloud Gate, auto-read `.code-mower/policy.yml`, and opt-in squash auto-merge.**
  Added multi-installation GitHub App support in Hosted Cloud Gate with
  per-installation token, halt, and rate-limit isolation, App-JWT repository
  installation discovery, webhook installation learning and validation, and
  optional `--installation-id` / `--installation-ids` (#1429). Added automatic
  `.code-mower/policy.yml` reading via the GitHub App API with SQLite caching,
  default-branch push-webhook invalidation, and explicit opt-in
  `contents: read` on `active_pr_ops` (#1433). Added the opt-in `auto_merge`
  schema to `.code-mower/policy.yml` and Cloud Gate policy projections (default
  off, squash-only, fail-closed) alongside multi-installation
  `CODE_MOWER_GITHUB_APP_INSTALLATION_IDS` checks in `doctor --container`
  (#1434). Wired `--allow-worker-clone-tokens` /
  `CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS` into the Cloud Gate CLI,
  surfaced `/readyz` capability flags, and retired `POST /policy-sync` /
  `CODE_MOWER_POLICY_SYNC_TOKEN` with scoped migration cleanup (#1435).
  Implemented opt-in Cloud Gate squash auto-merge for non-protected PRs using a
  single-repo uncached token (`contents: write`, `pull_requests: write`,
  `metadata: read`), strict fail-closed protected-path and review/drift checks,
  unconditional no-retry on merge PUT, and `CODE_MOWER_BUILDER:<vendor>`
  trailer preservation (#1436).
- **Zero-PAT worker clone tokens, `worker pair` handshake, blocked Check Run findings, and headless macOS hygiene.**
  Minted short-lived per-lease read-only clone tokens inside
  `POST /worker/claim` and consumed them directly in worker Git authentication
  with full absolute deadline enforcement across DNS, TCP connect, TLS
  handshake, HTTP headers/body, and JWT signing (#1432). Added
  `code-mower worker pair` for control-plane handshakes with optional Railway
  token sync, LaunchAgent ownership/collision guards, and smoke verification
  (#1430). Rendered sanitized structured Markdown findings (`finding_id`,
  severity, file, line, title/fix hint) and line annotations into blocked
  `code-mower/audit/<lane>` GitHub Check Runs (`output.text` +
  `output.annotations`), gated strictly on default-branch
  `publication.include_structured_findings` (#1424), and added opt-in
  `publication.include_structured_findings` support to `.code-mower/policy.yml`
  compiled into v1-compatible config for worker Check Run findings rendering
  (#1437). Added headless macOS
  LaunchAgent fallback (`LimitLoadToSessionType: ["Aqua", "Background"]` and
  `gui/<uid>` -> `user/<uid>`) in `worker_service.py` plus `UV_NO_CACHE=1` and
  `--pip-args=--no-cache-dir` hygiene in `self_update.py` (#1423).
- **Gate reliability, conditional multi-workflow P2 cap, and zero-workflow fleet diagnostics.**
  Carried conditional (`paths:`/`paths-ignore:`/`branches:`/`branches-ignore:`)
  `pull_request` CI workflow descriptors into P2 cap evaluation with
  fail-closed handling for incomplete discovery, incompatible runtimes, or
  truncated/invalid PR file lists (#1427, closing #1284). Recognized pure
  zero-workflow `.code-mower/policy.yml` Cloud Gate repositories in
  `doctor --fleet` and `fleet upgrade` while failing closed on malformed or
  symlinked policies and hybrid repos with legacy workflows or pins (#1425).
  Auto-retried once on transient GitHub comment-pagination drift during gate
  evaluation (#1426).
- **CI hardening and documentation alignment.**
  Added a fail-closed docs-only pull request CI fast-path (#1408), hardened
  Playwright Chromium installation in Board qualification and wired automated
  `calibration bench` CI and wheel rehearsal verification (#1428), and synced
  core and supporting operational guides with the v2.2.0 baseline (#1422,
  #1421).

## Upgrade

After confirming the tag and package on the selected index, upgrade a managed
v2.2.0 installation and verify the executable.

```bash
code-mower self-update --version 2.3.0
hash -r
code-mower --version
code-mower agent sync-rules
```

Expect `code-mower 2.3.0`. Follow the [upgrade guide](upgrade-existing-repo.md)
and [qualification contract](v230-qualification.md). The v2.2.0 rollback
reference uses wheel `25f67a89acfbf5bdd2a950eb5575c27b771dfd1061d5f3991304481b2b9c967c`
and sdist `9f5901bf93550684b07b153c3de8ecb7d059bce052ac8fd9d263d17e6cab5b47`.
Follow the [runbook](v230-release-runbook.md) for owner approval and publication.
