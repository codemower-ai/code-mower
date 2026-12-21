# GitHub App Service Setup And Key Rotation Runbook

This guide explains how an owner provisions, configures, deploys, and rotates credentials for the Code Mower `v2.2.0` GitHub App merge-bar and control-plane service (`#1088`, `#1386`), aligned with [ADR-1096](adr-1096-operator-rescope.md) and [Operator contract v1](operator-contract-v1.md).

## Security Posture And Invariants

The GitHub App service eliminates shared personal access tokens (PATs) and runs with a strict least-privilege architecture (DB-free by default, with an optional durable SQLite `GateStateStore` for worker leases and DB-backed policy sync):

- **Zero personal PATs:** Authentication uses only a GitHub App RS256 JWT exchanged in memory for short-lived installation access tokens that proactively refresh before expiry. `GITHUB_TOKEN` and `GH_TOKEN` are never read.
- **No `contents` permission (`read` or `write`):** Omitting `contents` prevents repository tree/blob reads, clones, archives, pushes, and merges at the GitHub permission layer.
- **Client-boundary `patch` stripping:** Because GitHub's `pull_requests: read` permission includes `patch` hunks on PR file listings, `GitHubAppClient` refuses diff/patch media types and strips `patch` and `diff_hunk` keys immediately upon JSON decode. Diffs never enter logs, checkpoints, or projections.
- **No merge authority:** Consistent with [Operator contract v1](operator-contract-v1.md), the App never merges pull requests (`operator_merge: false`, `merge_approval: human_required`).
- **Narrow DB-free `post_bounded_status` addendum (ADR #1146 Section 2.1):** In `active` profile, the only remote mutation permitted without durable state is idempotent `code-mower/gate` commit-status publication (`post_bounded_status`) keyed on `(repo_id, pr_number, head_sha)`. Unchanged statuses are skipped without issuing redundant `POST` writes.
- **Opt-in `active_pr_ops` profile (ADR-1096 v2 addendum):** Adds bounded PR housekeeping (`issues: write`, `pull_requests: write`, and optional `checks: write` via `CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE=true` + `CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS`) for managed labels (`builder:*`, `needs-*-audit`, `*-audit-done`, `*-audit-blocked`, `needs-owner`, `owner-decision`; `gate:override` is always forbidden), P2 check-in / owner-notify / fix-round comments, owner assignment, and `code-mower/audit/<lane>` check runs — while still forbidding `contents`, `workflows`, `administration`, and merge authority.
- **Optional durable SQLite `GateStateStore`:** Omitting `CODE_MOWER_GATE_STATE_DB` preserves zero-disk DB-free operation (`--read-only` rootfs compatible). Setting `CODE_MOWER_GATE_STATE_DB=/data/gate-state.db` with a persistent `/data` volume enables durable audit job leases, `code-mower worker` heartbeats, and signed `POST /policy-sync` repository policies.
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
| Contents (`contents`) | **No access** | **No access** | **No access** | **Forbidden** in all profiles; prevents clones, pushes, and merges |
| Administration / Workflows / Secrets | **No access** | **No access** | **No access** | **Forbidden** in all profiles |

Two fail-closed audit attestation paths are supported without ever trusting PR-branch `github-actions` workflows:

1. **Dedicated external reviewer GitHub Apps (default strict minimal 4-permission profile — no `actions` permission):** Configure explicit non-default `--trusted-audit-app-slug` (`CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS`) to trust `code-mower/audit/<lane>` **check runs** by `app.slug`, and/or `--trusted-audit-creator` (`CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_CREATORS`) to trust `code-mower/audit/<lane>` **commit statuses** by `creator.login` (GitHub's commit-status API identifies publishers via `creator.login`, so commit statuses require `--trusted-audit-creator`). `github-actions` and `github-actions[bot]` are explicitly forbidden in both allowlists at CLI startup and in the reconciler so PR-branch workflows can never forge audit verdicts.
2. **Legacy `local-audit-publication.yml` workflow comments (optional read-only `actions: read`):** Grant read-only `actions: read` on the GitHub App and enable `--actions-read` (or `CODE_MOWER_GITHUB_APP_ACTIONS_READ=1` / `actions_read_enabled=True`). The reconciler verifies each `CODE_MOWER_AUDIT_PUBLICATION` comment against real `GET /repos/{owner}/{repo}/actions/runs/{run_id}` and `/jobs` provenance via `audit_publication.attested()`. When `actions: read` is disabled, `CODE_MOWER_AUDIT_PUBLICATION` comments remain fail-closed `pending` (`unattested_publication_comment_actions_read_disabled`).

Subscribe the GitHub App webhook to these events (subscribe to `workflow_run` only if you opt into `actions: read`; otherwise `check_suite`, `check_run`, `status`, `issue_comment`, and bounded periodic polling cover completion):

- `pull_request`
- `pull_request_review`
- `issue_comment`
- `check_run`
- `check_suite`
- `status`
- `installation` and `installation_repositories` (enables immediate fail-closed revocation detection)

## Owner Setup Checklist

### 1. Create And Install The GitHub App

1. Open GitHub **Settings -> Developer settings -> GitHub Apps -> New GitHub App**.
2. Configure the webhook URL pointing to `https://<your-service-host>/webhook` and set a strong random webhook secret (store it in your secret manager for `CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET`).
3. Select **exact** permissions from the table above (`shadow` first for read-only verification; upgrade to `active` only when ready to publish `code-mower/gate`). Confirm **Contents** is set to **No access**.
4. Create the App, note the numeric **App ID**, and generate one **Private key** (PEM file). Store the private key exclusively in your secret manager or mounted mode-`0400` secret file — never commit it to Git.
5. Install the App using **Only select repositories** (explicit repository allowlist) and record the numeric **Installation ID** from the installation URL (`/settings/installations/<INSTALLATION_ID>`).

### 2. Required Environment Variables

| Variable | Required | Description |
| --- | --- | --- |
| `CODE_MOWER_GITHUB_APP_ID` | Yes | Numeric GitHub App ID |
| `CODE_MOWER_GITHUB_APP_SLUG` | For `active` / `active_pr_ops` | Required for `active` and `active_pr_ops` deployments (optional/unused in `shadow`); GitHub App URL slug (or pass `--app-slug`, e.g. `code-mower-gate`) used to derive `<app-slug>[bot]` for cross-restart commit-status idempotence and `checks: write` audit check-run attribution |
| `CODE_MOWER_GITHUB_APP_INSTALLATION_ID` | Yes | Numeric Installation ID |
| `CODE_MOWER_GITHUB_APP_PRIVATE_KEY` or `CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE` | Yes | RSA PEM private key content (secret env) or mounted file path |
| `CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST` | Yes | Comma-separated `owner/repo` list (empty fails closed) |
| `CODE_MOWER_GITHUB_APP_PROFILE` | No | `shadow` (default, read-only), `active`, or `active_pr_ops` |
| `CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE` | No | Set to `true` / `1` (or pass `--allow-checks-write`) to request optional `checks: write` for `code-mower/audit/<lane>` check-run publication (requires `active_pr_ops` and the App's own slug in `CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS`) |
| `CODE_MOWER_GATE_STATE_DB` | No | Optional SQLite file path (e.g., `/data/gate-state.db`) enabling durable `GateStateStore` job queue, worker heartbeats, and DB-backed repo policies; omit for zero-disk DB-free mode |
| `CODE_MOWER_WORKER_TOKEN` | For worker pool | Shared HMAC-SHA256 / Bearer secret authenticating `code-mower worker` requests (`POST /worker/claim`, `POST /worker/heartbeat`, `GET /worker/status`, and worker `POST /audit-verdicts`); requires `CODE_MOWER_GATE_STATE_DB` |
| `CODE_MOWER_POLICY_SYNC_TOKEN` | For DB policy sync | Shared HMAC-SHA256 secret authenticating signed `POST /policy-sync` requests from `code-mower policy sync-cloud --apply --cloud-gate-url`; requires `CODE_MOWER_GATE_STATE_DB` |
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
  -e CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS="$APP_SLUG" \
  -e CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET="$WEBHOOK_SECRET" \
  -e CODE_MOWER_WORKER_TOKEN="$WORKER_TOKEN" \
  -e CODE_MOWER_POLICY_SYNC_TOKEN="$POLICY_SYNC_TOKEN" \
  -v /path/to/app-key.pem:/run/secrets/github-app.pem:ro \
  -e CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE="/run/secrets/github-app.pem" \
  code-mower-github-app:local serve --host 0.0.0.0
```

## HTTP Endpoints, Worker Pool, And Signed Policy Sync

When serving (`code-mower github-app serve`), the control plane exposes:

| Endpoint | Auth | Purpose |
| --- | --- | --- |
| `POST /webhook` | GitHub `X-Hub-Signature-256` | Receives GitHub App webhook deliveries (`CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET`) |
| `GET /livez` | None | Process liveness probe (`200 ok` unless halted `503`; default container `HEALTHCHECK`) |
| `GET /healthz` | None | Aggregate service + poll-loop health (`503` while initializing, degraded, or halted) |
| `GET /readyz` | None | Per-repository poll state, `shadow_status_context`, and (when `GateStateStore` is enabled) `worker_pool` (`online_workers`, `versions`, `queue`) |
| `POST /worker/claim` | HMAC `CODE_MOWER_WORKER_TOKEN` | Long-poll audit job claim from durable `GateStateStore` (requires `CODE_MOWER_GATE_STATE_DB`) |
| `POST /worker/heartbeat` | HMAC `CODE_MOWER_WORKER_TOKEN` | Lease renewal and stale-SHA cancellation signal for active worker jobs |
| `GET /worker/status` | Bearer `CODE_MOWER_WORKER_TOKEN` | Redacted worker fleet, queue depth, and synced policy count snapshot (`code_mower.workerStatus.v1`) |
| `POST /policy-sync` | HMAC `CODE_MOWER_POLICY_SYNC_TOKEN` | Signed DB-backed repository policy upsert (requires `CODE_MOWER_GATE_STATE_DB`) |
| `POST /audit-verdicts` | HMAC `CODE_MOWER_WORKER_TOKEN` (standalone) or `CODE_MOWER_AUDIT_VERDICT_SECRET` (embedded callers with hooks) | Publishes `code-mower/audit/<lane>` check runs (when `active_pr_ops` + `checks: write` + trusted slug are enabled) and triggers gate re-evaluation |

- **Worker daemon onboarding:** Pair the control plane with outbound HTTPS `code-mower worker` daemons (`code-mower worker init --apply --control-plane-url https://<your-service-host>`) instead of per-repo GitHub Actions runners; see [v2 Zero-Workflow Onboarding](v2-zero-workflow-onboarding.md) and [Self-Hosted Mac Audit Runner](self-hosted-mac-runner.md).
- **Signed DB policy sync:** Push validated `.code-mower/policy.yml` projections directly into `GateStateStore` without redeploying env vars:
  ```sh
  code-mower policy sync-cloud --cloud-gate-url https://<your-service-host>
  code-mower policy sync-cloud --apply --cloud-gate-url https://<your-service-host>
  ```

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
