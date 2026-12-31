# GitHub App Service Setup And Key Rotation Runbook

This guide explains how an owner provisions, configures, deploys, and rotates credentials for the Code Mower `v2.3.0+` Cloud Gate GitHub App merge-bar and control-plane service (`#1088`, `#1386`, `#1420`), aligned with [ADR-1096](adr-1096-operator-rescope.md) and [Operator contract v1](operator-contract-v1.md).

## Security Posture And Invariants

The GitHub App service eliminates shared personal access tokens (PATs) and runs with a strict least-privilege architecture (DB-free by default, with an optional durable SQLite `GateStateStore` for worker leases and SQLite-cached default-branch `.code-mower/policy.yml` auto-read):

- **Zero personal PATs:** Authentication uses only a GitHub App RS256 JWT exchanged in memory for short-lived installation access tokens that proactively refresh before expiry. `GITHUB_TOKEN` and `GH_TOKEN` are never read.
- **Zero `contents` permission by default:** In `shadow`, `active`, and base `active_pr_ops`, omitting `contents` prevents repository tree/blob reads, clones, archives, pushes, and merges at the GitHub permission layer. Operators on `active_pr_ops` can explicitly opt into bounded `contents: read` for default-branch `.code-mower/policy.yml` auto-read (`--allow-policy-auto-read` / `CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ=1`, plus `push` webhook subscription for cache invalidation) and/or short-lived per-lease single-repo worker clone tokens (`--allow-worker-clone-tokens` / `CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS=1`), or an uncached single-repo `contents: write` token solely for opt-in non-protected squash auto-merge (`--allow-auto-merge` / `CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE=1`).
- **Client-boundary `patch` stripping:** Because GitHub's `pull_requests: read` permission includes `patch` hunks on PR file listings, `GitHubAppClient` refuses diff/patch media types and strips `patch` and `diff_hunk` keys immediately upon JSON decode. Diffs never enter logs, checkpoints, or projections.
- **No merge authority by default:** Consistent with [Operator contract v1](operator-contract-v1.md), the App never merges pull requests by default (`operator_merge: false`, `merge_approval: human_required`). Only when an operator explicitly enables `--allow-auto-merge` / `CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE=1` on `active_pr_ops` **and** the repository's active policy projection enables `auto_merge.enabled: true` (from `.code-mower/policy.yml` or a configured repo policy projection) does the App mint an uncached single-repo token (`contents: write`, `pull_requests: write`, `metadata: read`) for an atomic, no-retry `PUT /repos/{owner}/{repo}/pulls/{number}/merge` (`merge_method: "squash"`, bound to `head_sha`) on clean, non-protected PRs when `code-mower/gate` is `success`. Auto-merge preserves `CODE_MOWER_BUILDER:<vendor>` trailers and fails closed on protected paths, `CHANGES_REQUESTED` reviews from configured owner logins (`CODE_MOWER_GITHUB_APP_OWNER_LOGINS` or `owner_logins` in the repository policy), owner-hold or audit-blocked labels, missing required auto-merge labels, non-clean mergeability, or head/base/label drift (non-protected PRs do not require a separate human `APPROVED` review).
- **Narrow DB-free `post_bounded_status` addendum (ADR #1146 Section 2.1):** In `active` profile, the only remote mutation permitted without durable state is idempotent `code-mower/gate` commit-status publication (`post_bounded_status`) keyed on `(repo_id, pr_number, head_sha)`. Unchanged statuses are skipped without issuing redundant `POST` writes.
- **Opt-in `active_pr_ops` profile (ADR-1096 v2 addendum):** Adds bounded PR housekeeping (`issues: write`, `pull_requests: write`, and optional `checks: write` via `CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE=true` + `CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS`) for managed labels (`builder:*`, `needs-*-audit`, `*-audit-done`, `*-audit-blocked`, `needs-owner`, `owner-decision`; `gate:override` is always forbidden), P2 check-in / owner-notify / fix-round comments, owner assignment, and `code-mower/audit/<lane>` check runs, plus the explicit opt-in `contents` capabilities above — while unconditionally forbidding `workflows`, `administration`, and `secrets` in all profiles.
- **Optional durable SQLite `GateStateStore`:** Omitting `CODE_MOWER_GATE_STATE_DB` preserves zero-disk DB-free operation (`--read-only` rootfs compatible). Setting `CODE_MOWER_GATE_STATE_DB=/data/gate-state.db` with a persistent `/data` volume enables durable audit job leases, `code-mower worker` heartbeats, and SQLite-cached default-branch `.code-mower/policy.yml` projections (invalidated on default-branch `push` webhooks; `POST /policy-sync` and `CODE_MOWER_POLICY_SYNC_TOKEN` were retired in `v2.3.0`).
- **Polling-first reconciliation + webhook acceleration:** Periodic polling sweeps with ETag (`If-None-Match` / `304 Not Modified`) conditional GETs and rate-limit header backoff (`X-RateLimit-Remaining` / `Retry-After`) are mandatory from day one. Webhooks accelerate evaluation but are never the sole source of truth.
- **Separate delivery deduplication and evaluation serialization:** `DeliveryDeduplicator` suppresses exact redeliveries by `X-GitHub-Delivery`, while `EvaluationCoordinator` serializes concurrent evaluations per `(repo_id, pr_number, head_sha)` with a fresh-state latch so reviewer completions or policy label updates on the same `head_sha` are never suppressed.
- **Fail-closed revocation halt:** Any installation revocation, suspension, repository removal, permission violation, or unrecoverable `401`/`403`/`404` immediately clears cached tokens, halts all mutations, marks `/healthz` unhealthy (`503`), and surfaces one deduplicated `OwnerActionDiagnostic`.

## Least-Privilege Permission Profiles

Inspect any profile locally at any time:

```sh
code-mower github-app profile-check --profile shadow --json
code-mower github-app profile-check --profile active --json
code-mower github-app profile-check --profile active_pr_ops --json
```

| GitHub App Permission | `shadow` Profile (Default) | `active` Profile | `active_pr_ops` Profile (Opt-In) | Notes |
| --- | --- | --- | --- | --- |
| Metadata (`metadata`) | Read-only | Read-only | Read-only | Mandatory GitHub App baseline |
| Pull requests (`pull_requests`) | Read-only | Read-only | **Read and write** | Client strips `patch` and `diff_hunk` at HTTP boundary |
| Issues (`issues`) | Read-only | Read-only | **Read and write** | Managed labels, owner assignment, and bounded PR comments in `active_pr_ops` |
| Checks (`checks`) | Read-only | Read-only (optional Write) | Read-only (optional **Write**) | Opt into `checks: write` via `CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE=true` + `CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS` to publish `code-mower/audit/<lane>` check runs |
| Commit statuses (`statuses`) | Read-only | **Read and write** | **Read and write** | Idempotent `code-mower/gate` status publication (`post_bounded_status`) |
| Actions (`actions`) | **No access** (default) / optional Read-only (`--actions-read`) | **No access** (default) / optional Read-only (`--actions-read`) | **No access** (default) / optional Read-only (`--actions-read`) | Omit for the strict minimal profile with dedicated external reviewer Apps or `code-mower worker`; opt in to read-only `actions: read` only if attesting legacy `local-audit-publication.yml` workflow comments via `/actions/runs/{run_id}` + `/jobs`. `actions: write` is **always forbidden**. |
| Contents (`contents`) | **No access** | **No access** | **No access** (default) / optional Read-only or single-repo Write | Omitted by default in all profiles. On `active_pr_ops` only, operators may explicitly opt into `contents: read` for `--allow-policy-auto-read` (plus `push` webhook) and/or `--allow-worker-clone-tokens`, or uncached single-repo `contents: write` solely for `--allow-auto-merge` on non-protected PRs. |
| Administration / Workflows / Secrets | **No access** | **No access** | **No access** | **Forbidden** in all profiles |

Two fail-closed audit attestation paths are supported without ever trusting PR-branch `github-actions` workflows:

1. **Dedicated external reviewer GitHub Apps (default strict minimal 4-permission profile — no `actions` permission):** Configure explicit non-default `--trusted-audit-app-slug` (`CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS`) to trust `code-mower/audit/<lane>` **check runs** by `app.slug`, and/or `--trusted-audit-creator` (`CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_CREATORS`) to trust `code-mower/audit/<lane>` **commit statuses** by `creator.login` (GitHub's commit-status API identifies publishers via `creator.login`, so commit statuses require `--trusted-audit-creator`). `github-actions` and `github-actions[bot]` are explicitly forbidden in both allowlists at CLI startup and in the reconciler so PR-branch workflows can never forge audit verdicts.
2. **Legacy `local-audit-publication.yml` workflow comments (optional read-only `actions: read`):** Grant read-only `actions: read` on the GitHub App and enable `--actions-read` (or `CODE_MOWER_GITHUB_APP_ACTIONS_READ=1` / `actions_read_enabled=True`). The reconciler verifies each `CODE_MOWER_AUDIT_PUBLICATION` comment against real `GET /repos/{owner}/{repo}/actions/runs/{run_id}` and `/jobs` provenance via `audit_publication.attested()`. When `actions: read` is disabled, `CODE_MOWER_AUDIT_PUBLICATION` comments remain fail-closed `pending` (`unattested_publication_comment_actions_read_disabled`).

Subscribe the GitHub App webhook to these events (subscribe to `workflow_run` only if you opt into `actions: read`, and subscribe to `push` when opting into `--allow-policy-auto-read` so default-branch `.code-mower/policy.yml` updates invalidate the SQLite cache immediately; otherwise `check_suite`, `check_run`, `status`, `issue_comment`, and bounded periodic polling cover completion):

- `pull_request`
- `pull_request_review`
- `issue_comment`
- `check_run`
- `check_suite`
- `status`
- `push` (required when `--allow-policy-auto-read` / `CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ=1` is enabled)
- `installation` and `installation_repositories` (enables immediate fail-closed revocation detection)

## Owner Setup Checklist

### 1. Create And Install The GitHub App

1. Open GitHub **Settings -> Developer settings -> GitHub Apps -> New GitHub App**.
2. Configure the webhook URL pointing to `https://<your-service-host>/webhook` and set a strong random webhook secret (store it in your secret manager for `CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET`).
3. Select **exact** permissions from the table above (`shadow` first for read-only verification; upgrade to `active` or `active_pr_ops` only when ready). Keep **Contents** set to **No access** unless explicitly opting into `active_pr_ops` policy auto-read / worker clone tokens (`Read-only`) or non-protected squash auto-merge (`Read and write`).
4. Create the App, note the numeric **App ID**, and generate one **Private key** (PEM file). Store the private key exclusively in your secret manager or mounted mode-`0400` secret file — never commit it to Git.
5. Install the App using **Only select repositories** (explicit repository allowlist) and record each numeric **Installation ID** from the installation URL (`/settings/installations/<INSTALLATION_ID>`). For multi-installation deployments across multiple orgs or accounts, configure `CODE_MOWER_GITHUB_APP_INSTALLATION_IDS` (or rely on App-JWT installation discovery).

### 2. Required Environment Variables

| Variable | Required | Description |
| --- | --- | --- |
| `CODE_MOWER_GITHUB_APP_ID` | Yes | Numeric GitHub App ID |
| `CODE_MOWER_GITHUB_APP_SLUG` | For `active` / `active_pr_ops` | Required for `active` and `active_pr_ops` deployments (optional/unused in `shadow`); GitHub App URL slug (or pass `--app-slug`, e.g. `code-mower-gate`) used to derive `<app-slug>[bot]` for cross-restart commit-status idempotence and `checks: write` audit check-run attribution |
| `CODE_MOWER_GITHUB_APP_INSTALLATION_ID` | Single-installation (optional for multi-install) | Numeric default Installation ID (omit when using `CODE_MOWER_GITHUB_APP_INSTALLATION_IDS` or App-JWT repository installation discovery) |
| `CODE_MOWER_GITHUB_APP_INSTALLATION_IDS` | No | Comma-separated numeric installation IDs or `owner/repo=id` mappings (CLI: `--installation-ids`) for multi-installation GitHub App deployments with per-installation token, halt, and rate-limit isolation |
| `CODE_MOWER_GITHUB_APP_PRIVATE_KEY` or `CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE` | Yes | RSA PEM private key content (secret env) or mounted file path |
| `CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST` | Yes | Comma-separated `owner/repo` slugs and/or `owner/*` wildcards (optionally suffixed `:shadow` or `:active`; exact `owner/repo` overrides `owner/*`; empty fails closed) |
| `CODE_MOWER_GITHUB_APP_ACTIVE_REPOS` | No | Comma-separated `owner/repo` slugs and/or `owner/*` wildcards (CLI: `--active-repos`) opted into active gate publication when the allowlist mixes shadow and active repos (exact `owner/repo` overrides `owner/*`) |
| `CODE_MOWER_GITHUB_APP_PROFILE` | No | `shadow` (default, read-only), `active`, or `active_pr_ops` |
| `CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE` | No | Set to `true` / `1` (or pass `--allow-checks-write`) to request optional `checks: write` for `code-mower/audit/<lane>` check-run publication (requires `active_pr_ops` and the App's own slug in `CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS`) |
| `CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ` | No | Set to `1` / `true` (or pass `--allow-policy-auto-read`) on `active_pr_ops` with `contents: read` + `push` webhook to auto-read default-branch `.code-mower/policy.yml` / `code-mower.yml` into SQLite (`CODE_MOWER_GATE_STATE_DB`) and invalidate on default-branch `push` |
| `CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS` | No | Set to `1` / `true` (or pass `--allow-worker-clone-tokens`) on `active_pr_ops` with `contents: read` to mint short-lived per-lease single-repo read-only clone tokens inside `POST /worker/claim` |
| `CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE` | No | Set to `1` / `true` (or pass `--allow-auto-merge`) on `active_pr_ops` with `contents: write` to allow atomic squash auto-merge (`PUT /repos/{owner}/{repo}/pulls/{number}/merge`, bound to `head_sha`) on clean, non-protected PRs for repos whose active policy projection enables `auto_merge.enabled: true` (via `.code-mower/policy.yml` or a configured repo policy projection) |
| `CODE_MOWER_GATE_STATE_DB` | No | Optional SQLite file path (e.g., `/data/gate-state.db`) enabling durable `GateStateStore` job queue, worker heartbeats, and SQLite-cached `.code-mower/policy.yml` auto-read projections; omit for zero-disk DB-free mode |
| `CODE_MOWER_WORKER_TOKEN` | For worker pool | Shared HMAC-SHA256 / Bearer secret authenticating `code-mower worker` requests (`POST /worker/claim`, `POST /worker/heartbeat`, `GET /worker/status`, and worker `POST /audit-verdicts`); requires `CODE_MOWER_GATE_STATE_DB` |
| `CODE_MOWER_GATE_S2S_SECRET` | For S2S decisions / gate events | Shared HMAC-SHA256 secret authenticating inbound S2S `POST /internal/decisions` requests via `X-Code-Mower-Signature-256` (requires `CODE_MOWER_GATE_STATE_DB`) and signing outbound `/api/internal/gate/events` payloads via `x-codemower-timestamp` + `x-codemower-signature-256` |
| `CODE_MOWER_AUDIT_VERDICT_SECRET` | Embedded callers only | Optional HMAC-SHA256 secret for external (non-worker) `POST /audit-verdicts` submissions in programmatic/embedded servers that pass both `on_audit_verdict` and `audit_dispatch_ledger`; leave unset for standalone CLI / container `serve` (which fails closed if set without those hooks and uses `CODE_MOWER_WORKER_TOKEN` + `CODE_MOWER_GATE_STATE_DB` instead) |
| `CODE_MOWER_AUDIT_VERDICT_TRUSTED_LANES` | No | Comma-separated audit lanes accepted on `POST /audit-verdicts` and queued for workers (default `codex,claude,antigravity`) |
| `CODE_MOWER_PR_BUDGET_MAX_LOC` | No | Optional advisory PR budget max changed LOC (CLI: `--max-loc`; default `600` when budget checks are enabled) |
| `CODE_MOWER_PR_BUDGET_MAX_FILES` | No | Optional advisory PR budget max changed files (CLI: `--max-files`; default `15` when budget checks are enabled) |
| `CODE_MOWER_GITHUB_APP_ACTIONS_READ` | No | Set to `1` / `true` (or pass `--actions-read`) to opt into read-only `actions: read` for attesting legacy `local-audit-publication.yml` comments via `/actions/runs/{run_id}` + `/jobs` (default `false`) |
| `CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS` | No | Comma-separated dedicated reviewer GitHub App slugs (or repeat `--trusted-audit-app-slug`) trusted for `code-mower/audit/<lane>` **check runs** via `app.slug` (`github-actions` forbidden; commit statuses require `CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_CREATORS`) |
| `CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_CREATORS` | No | Comma-separated dedicated reviewer bot logins (or repeat `--trusted-audit-creator`) trusted for `code-mower/audit/<lane>` **commit statuses** via `creator.login` (`github-actions[bot]` forbidden) |
| `CODE_MOWER_GITHUB_APP_OWNER_LOGINS` | No | Comma-separated repository owner GitHub logins (or repeat `--owner-login`) whose exact-HEAD `APPROVED` PR review unblocks protected-path and test-integrity guardrails |
| `CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET` | For `serve` | HMAC-SHA256 webhook secret (`X-Hub-Signature-256`) |
| `CODE_MOWER_GITHUB_APP_POLL_INTERVAL_SECONDS` | No | Periodic polling interval in seconds (default `120`, minimum `10`) |
| `CODE_MOWER_GITHUB_APP_HOST` | No | HTTP bind host for `serve` and container `HEALTHCHECK` (default `0.0.0.0`; wildcard bind hosts normalize to `127.0.0.1` / `[::1]` when probing) |
| `CODE_MOWER_GITHUB_APP_PORT` or `PORT` | No | HTTP bind port for `serve` and container `HEALTHCHECK` (`CODE_MOWER_GITHUB_APP_PORT` takes precedence over `PORT`; default `8080`; overrides stay aligned automatically on Cloud Run and Docker) |
| `CODE_MOWER_GITHUB_APP_CALLBACK_URL` | No | Optional HTTPS callback URL for `HttpCallbackTaskDispatcher` (omit for default `InlineTaskDispatcher`) |

### 3. Verify With Single-Shot `--once` Reconciliation

Run a deterministic single-shot shadow sweep before enabling resident serving or `active` mutations:

```sh
code-mower github-app reconcile --once --profile shadow --json
```

Expected behavior:
- Exit code `0` with `halted: false`.
- Every allowlisted open PR reports `status: "shadow_observed"` with zero write calls.
- Any non-allowlisted repository is rejected fail-closed.

## Portable Container Deployment

Build and run the non-root container using [docker/gate.Dockerfile](../docker/gate.Dockerfile) from the repository root (or an extracted source distribution / materialized package directory containing `docker/gate.Dockerfile` and `pyproject.toml`). DB-free mode runs with `--read-only` rootfs and zero disk persistence; `docker/gate.Dockerfile` also creates `/data` (owned by `10001:10001`, mode `0700`) so operators can mount a persistent volume at `/data` and set `CODE_MOWER_GATE_STATE_DB=/data/gate-state.db` when enabling `GateStateStore`. Because the container runs as non-root UID/GID `10001:10001`, ensure any bind-mounted mode-`0400` private key file is readable by that user (`chown 10001:10001 /path/to/app-key.pem && chmod 0400 /path/to/app-key.pem`), mounted via a runtime secret manager or Docker secret (`uid=10001,mode=0400`), or injected from a secret store via `CODE_MOWER_GITHUB_APP_PRIVATE_KEY`:

```sh
docker build -f docker/gate.Dockerfile -t code-mower-github-app:local .

# Single-shot shadow verification with read-only root filesystem (DB-free mode):
docker run --rm --read-only \
  -e CODE_MOWER_GITHUB_APP_ID="$APP_ID" \
  -e CODE_MOWER_GITHUB_APP_INSTALLATION_ID="$INSTALL_ID" \
  -e CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST="owner/repo" \
  -e CODE_MOWER_GITHUB_APP_PROFILE="shadow" \
  -v /path/to/app-key.pem:/run/secrets/github-app.pem:ro \
  -e CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE="/run/secrets/github-app.pem" \
  code-mower-github-app:local reconcile --once --json

# Resident webhook + polling server with durable SQLite GateStateStore (portable across Railway, Cloud Run, Fly.io, ECS, K8s, Docker):
docker run --rm --read-only -p 8080:8080 \
  -v code-mower-gate-data:/data \
  -e CODE_MOWER_GATE_STATE_DB="/data/gate-state.db" \
  -e CODE_MOWER_GITHUB_APP_ID="$APP_ID" \
  -e CODE_MOWER_GITHUB_APP_SLUG="$APP_SLUG" \
  -e CODE_MOWER_GITHUB_APP_INSTALLATION_ID="$INSTALL_ID" \
  -e CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST="owner/repo" \
  -e CODE_MOWER_GITHUB_APP_PROFILE="active_pr_ops" \
  -e CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE="true" \
  -e CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ="1" \
  -e CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS="$APP_SLUG" \
  -e CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET="$WEBHOOK_SECRET" \
  -e CODE_MOWER_WORKER_TOKEN="$WORKER_TOKEN" \
  -v /path/to/app-key.pem:/run/secrets/github-app.pem:ro \
  -e CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE="/run/secrets/github-app.pem" \
  code-mower-github-app:local serve --host 0.0.0.0
```

## HTTP Endpoints, Worker Pool, And Auto-Read Policy

When serving (`code-mower github-app serve`), the control plane exposes:

| Endpoint | Auth | Purpose |
| --- | --- | --- |
| `POST /webhook` | GitHub `X-Hub-Signature-256` | Receives GitHub App webhook deliveries (`CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET`), including default-branch `push` invalidations when `--allow-policy-auto-read` is enabled |
| `GET /livez` | None | Process liveness probe (`200 ok` unless halted `503`; default container `HEALTHCHECK`) |
| `GET /healthz` | None | Aggregate service + poll-loop health (`503` while initializing, degraded, or halted) |
| `GET /readyz` | None | Per-repository poll state, `shadow_status_context`, `policy_auto_read_enabled` / `worker_clone_tokens_enabled` capability flags, and (when `GateStateStore` is enabled) `worker_pool` (`online_workers`, `versions`, `queue`) |
| `POST /worker/claim` | HMAC `CODE_MOWER_WORKER_TOKEN` | Long-poll audit job claim from durable `GateStateStore` (requires `CODE_MOWER_GATE_STATE_DB`); includes a short-lived per-lease single-repo read-only clone token when `--allow-worker-clone-tokens` is enabled |
| `POST /worker/heartbeat` | HMAC `CODE_MOWER_WORKER_TOKEN` | Lease renewal and stale-SHA cancellation signal for active worker jobs |
| `POST /worker/drain` | Bearer `CODE_MOWER_WORKER_TOKEN` | Drains a worker or the global pool (`worker_id: "*"`) so zero new leases are claimed while in-flight jobs finish before upgrades (returns a server-generated `drain_token` for CAS ownership on resume) |
| `POST /worker/resume` | Bearer `CODE_MOWER_WORKER_TOKEN` | Clears an active drain record so workers resume claiming jobs (validating `expected_drain_token` when CAS ownership is supplied) |
| `GET /worker/status` | Bearer `CODE_MOWER_WORKER_TOKEN` | Redacted worker fleet, drain state, queue depth, and cached policy count snapshot (`code_mower.workerStatus.v1`) |
| `POST /audit-verdicts` | HMAC `CODE_MOWER_WORKER_TOKEN` (standalone) or `CODE_MOWER_AUDIT_VERDICT_SECRET` (embedded callers with hooks) | Publishes `code-mower/audit/<lane>` check runs (when `active_pr_ops` + `checks: write` + trusted slug are enabled) and triggers gate re-evaluation |
| `POST /internal/decisions` | `X-Code-Mower-Signature-256` HMAC-SHA256 (`CODE_MOWER_GATE_S2S_SECRET`) | Persists exact-HEAD S2S owner resolutions (`protected_path`, `pr_size`, `test_integrity`) and finding waivers (`lane:finding_id`) in SQLite `control_plane_decisions` (requires `CODE_MOWER_GATE_STATE_DB`) and triggers immediate PR reconciliation |

- **Removed legacy policy-sync (`v3.0.0`) & versioned auto-read cache (`v3.2.0`):** `POST /policy-sync` (requests now return HTTP `404`), `CODE_MOWER_POLICY_SYNC_TOKEN`, `code-mower policy sync-cloud`, and `CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON` / `CODE_MOWER_GITHUB_APP_REPO_POLICIES_FILE` (which now fail closed at startup) were removed in favor of automatic default-branch `.code-mower/policy.yml` reading via `--allow-policy-auto-read` / `CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ=1`. Versioned SQLite cache tags activate newly added policy fields (such as opt-in `steward` rolling CI comments and behind-base branch auto-updates, or `effort` tiers) immediately on Cloud Gate upgrades.
- **Worker daemon onboarding:** Pair the control plane with outbound HTTPS `code-mower worker` daemons (`code-mower worker pair --apply --control-plane-url https://<your-service-host>` — omit `--apply` first for a dry-run preview — or `code-mower worker init --apply --control-plane-url https://<your-service-host>`) instead of per-repo GitHub Actions runners; see [v2 Zero-Workflow Onboarding](v2-zero-workflow-onboarding.md) and [Self-Hosted Mac Audit Runner](self-hosted-mac-runner.md).

### Pluggable Task Dispatch

By default, the service uses `InlineTaskDispatcher` (zero external queue or cloud SDK required). When deploying behind Cloud Tasks, SQS/HTTP bridges, or an external worker queue, set `CODE_MOWER_GITHUB_APP_CALLBACK_URL` (or instantiate `HttpCallbackTaskDispatcher`) to forward closed `code_mower.githubAppReconcileTask.v1` JSON payloads to your worker endpoint.

## Private Key Rotation Runbook (Zero Downtime)

GitHub Apps support multiple active private keys simultaneously, enabling zero-downtime rotation:

1. **Generate a new key in GitHub:** Open your GitHub App settings -> **Private keys** -> **Generate a private key**. Do **not** delete the old key yet.
2. **Stage the new key in your secret store:** Create a new secret version containing the newly downloaded PEM file (keep file permissions `0400` / secret-manager access tightly scoped).
3. **Verify offline with `--once`:** Run a single-shot shadow check against the new key version:
   ```sh
   code-mower github-app reconcile --once --profile shadow --json
   ```
   Confirm exit code `0`, `halted: false`, and successful token exchange.
4. **Roll the resident container:** Deploy the new secret version to the resident service and verify `GET /healthz` returns HTTP `200` with `"status": "ok"`.
5. **Revoke the old key in GitHub:** Once all old container replicas have drained (typically after 10 minutes — GitHub App JWTs expire in at most 10 minutes), delete the previous private key in GitHub App settings.
6. **Confirm steady state:** Run one final `GET /healthz` check and confirm the next periodic polling sweep completes cleanly.

## Webhook Secret Rotation Runbook

1. Generate a new high-entropy secret string and stage it in your secret manager.
2. Update the webhook secret in GitHub App settings and immediately roll the resident service with the updated `CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET`.
3. During the brief cutover window, any webhook delivery rejected with `401` is automatically healed by the next periodic polling sweep (or an immediate `reconcile --once` run).

## Revocation And Incident Recovery

When an installation is uninstalled (`404`), suspended (`403`), has permissions expanded/reduced outside the configured profile, or has its key revoked (`401`):

1. `InstallationTokenProvider` immediately drops the in-memory token, halts all mutations, and retains one deduplicated `OwnerActionDiagnostic` (`schema: code_mower.githubAppOwnerAction.v1`).
2. `GET /healthz` switches to HTTP `503` with `"status": "halted"` and returns the single `owner_action` instruction.
3. `reconcile --once` exits with code `2` and prints the same `owner_action`.
4. **Owner recovery:**
   - Resolve the root cause in GitHub (re-install the App, unsuspend installation, fix permissions to match the profile table, or rotate the private key).
   - Verify recovery with `code-mower github-app reconcile --once --profile shadow --json`.
   - Restart the resident service (or invoke `reset_after_owner_recovery()` in embedded runners) so a fresh installation token is verified against the profile before mutations resume.
