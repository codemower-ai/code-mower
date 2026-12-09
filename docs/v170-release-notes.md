# Code Mower v1.7.0 Release Notes

v1.7.0 delivers the foundational v1.7 runtime capabilities alongside post-v1.6.2
reliability, security, and performance hardening: DB-free GitHub App service
credentials and webhook/reconciliation gate evaluation, non-root Linux container
runtime packaging with Compose pilot and `doctor --container`, shared Python ACP
v1 stdio client with validated results and sanitized Board telemetry, local
pre-flight adversarial audit (`code-mower preflight`), opt-in sanitized findings
summaries with read-only `audit_verdict_get` MCP exposure, and workflow/gate
hardening. It preserves the existing v1.6 privacy, Slack, Board, Graphify, and
hosted-service boundaries and keeps durable autonomous dispatch deferred to
v1.8 per accepted ADR-1096.

## What changed

- **GitHub App service credentials and DB-free gate reconciliation (#1088, #1170, #1185, #1189).**
  Adds GitHub App JWT/installation-token credential handling, DB-free webhook
  and periodic reconciliation evaluation publishing `code-mower/gate`, and gate
  container packaging (`docker/gate.Dockerfile`, `docs/github-app-setup.md`).
  Generated workflows support an optional SHA-pinned GitHub App token with
  `github.token` fallback while keeping private keys off self-hosted audit
  runners (#1185), and quiet label-write tokens plus newest-first `head_sha`
  attestation short-circuiting eliminate App-token label storms (#1188, #1189).
- **Non-root Linux container runtime, Compose pilot, and `doctor --container` (#1086, #1187).**
  Packages a non-root Linux runtime container (`docker/runtime.Dockerfile`),
  Docker Compose pilot overlays (`docker/compose.yaml`,
  `docker/compose.secrets.yaml`), secret-file entrypoint hydration
  (`container_entrypoint.py`), and `code-mower doctor --container` diagnostics
  (`docs/linux-container-runtime.md`).
- **Shared Python ACP v1 stdio transport, validated results, and sanitized Board telemetry (#1115, #1116, #1169, #1171).**
  Introduces the optional `acp` extra and shared Python ACP v1 stdio client with
  capability negotiation (`code_mower.acp.client`, `docs/acp-transport.md`),
  paired with a fail-closed validated results boundary and sanitized Board and
  usage telemetry (`code_mower.acp.validation`, `code_mower.acp.telemetry`).
- **Local pre-flight adversarial audit CLI (#1175, #1186).**
  Adds `code-mower preflight` so developers and orchestrators can run a local
  pre-PR adversarial review pass before opening or updating a pull request.
- **Opt-in sanitized findings summary and read-only `audit_verdict_get` MCP (#1152, #1165).**
  Supports opt-in sanitized findings summaries on audit publication and exposes
  read-only `audit_verdict_get` through the MCP surface without leaking raw
  source, diffs, or transcripts.
- **Gate, labeler, worktree, and audit-runner reliability hardening (#1166, #1180–#1182, #1184, #1192, #1193).**
  `doctor` detects the GitHub public-repo `pull_request_target` default policy
  block (#1166); worktree preparation skips redundant remote fetches when local
  `origin/<base>` already matches the live PR base SHA (#1180); `submit-staged`
  retries transient seal step propagation lag (#1181); GitHub transport payload
  decoding uses a bounded 8 MiB cap instead of the 256 KiB state cap (#1182);
  read-only Codex audit subprocesses receive an ephemeral per-run `0o700`
  scratch `TMPDIR` (#1184); auto-merge revalidates the authorization label
  before every retry attempt (#1192); and decision reconciliation skips
  stale-head audit comments (#1193).
- **CI performance, dependency hygiene, and strategy documentation (#1161–#1164, #1168, #1183, #1191).**
  Tiers PR CI to parallel Python 3.12 unittest execution while preserving the
  full Python 3.12–3.14 matrix on `release/*`, `main`, and tags (#1190, #1191);
  bumps `pytest` to `9.2.0` and widens `mcp` to `<2.4` (#1161); consolidates
  GitHub Actions SHA pins (#1162); adds `.github/CODEOWNERS` for protected
  paths (#1163); and publishes the sanitized Phase 0B empirical cross-vendor
  interop matrix (#1168), `v2-strategy-synthesis.md` sync (#1164), and Day 1–2
  operational roadmap updates with the `<=600 LOC` slice guideline (#1183).

## Upgrade

After publication, upgrade one stable tool environment and verify it:

```bash
uv tool install --python 3.12 --reinstall --refresh-package code-mower \
  code-mower==1.7.0
code-mower --version
code-mower doctor --adoption --repo OWNER/REPO --concise
```

Existing repositories should preview setup drift before applying generated
workflow updates. Auto-merge remains off until the repository owner adds the
configured label to a PR. Optional extras (`[acp]`, `[github-app]`, `[coworker]`)
remain opt-in and outside the base dependency set.

## Qualification boundary

The release is built once from the reviewed release PR merge SHA and qualified
as the exact retained wheel and sdist. Acceptance covers Python 3.12 through
3.14, fresh install, v1.6.2 upgrade and disposable rollback, GitHub App
service-credential and DB-free reconciliation checks, Linux container runtime
and `doctor --container` checks, ACP v1 stdio client/validation/telemetry
regression coverage, `code-mower preflight`, sanitized findings summary and
read-only `audit_verdict_get` MCP, workflow/gate/auto-merge hardening,
release-event `resolve-run` binding, independent exact-head review, publication
without rebuilding, and canonical reinstall. See the
[v1.7.0 qualification contract](v170-qualification.md).
