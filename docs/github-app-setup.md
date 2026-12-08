# GitHub App Service Setup And Key Rotation Runbook

This guide explains how an owner provisions, configures, deploys, and rotates credentials for the Code Mower `v1.7` DB-free GitHub App merge-bar service (`#1088`), aligned with [ADR-1096](adr-1096-operator-rescope.md) and [Operator contract v1](operator-contract-v1.md).

## Security Posture And Invariants

The GitHub App service eliminates shared personal access tokens (PATs) and runs with a strict least-privilege, DB-free architecture:

- **Zero personal PATs:** Authentication uses only a GitHub App RS256 JWT exchanged in memory for short-lived installation access tokens that proactively refresh before expiry. `GITHUB_TOKEN` and `GH_TOKEN` are never read.
- **No `contents` permission (`read` or `write`):** Omitting `contents` prevents repository tree/blob reads, clones, archives, pushes, and merges at the GitHub permission layer.
- **Client-boundary `patch` stripping:** Because GitHub's `pull_requests: read` permission includes `patch` hunks on PR file listings, `GitHubAppClient` refuses diff/patch media types and strips `patch` and `diff_hunk` keys immediately upon JSON decode. Diffs never enter logs, checkpoints, or projections.
- **No merge authority:** Consistent with [Operator contract v1](operator-contract-v1.md), the App never merges pull requests (`operator_merge: false`, `merge_approval: human_required`).
- **Narrow DB-free `post_bounded_status` addendum (ADR #1146 Section 2.1):** In `active` profile, the only remote mutation permitted without durable `#1087` state is idempotent `code-mower/gate` commit-status publication (`post_bounded_status`) keyed on `(repo_id, pr_number, head_sha)`. Unchanged statuses are skipped without issuing redundant `POST` writes.
- **Polling-first reconciliation + webhook acceleration:** Periodic polling sweeps with ETag (`If-None-Match` / `304 Not Modified`) conditional GETs and rate-limit header backoff (`X-RateLimit-Remaining` / `Retry-After`) are mandatory from day one. Webhooks accelerate evaluation but are never the sole source of truth.
- **Separate delivery deduplication and evaluation serialization:** `DeliveryDeduplicator` suppresses exact redeliveries by `X-GitHub-Delivery`, while `EvaluationCoordinator` serializes concurrent evaluations per `(repo_id, pr_number, head_sha)` with a fresh-state latch so reviewer completions or policy label updates on the same `head_sha` are never suppressed.
- **Fail-closed revocation halt:** Any installation revocation, suspension, repository removal, permission violation, or unrecoverable `401`/`403`/`404` immediately clears cached tokens, halts all mutations, marks `/healthz` unhealthy (`503`), and surfaces one deduplicated `OwnerActionDiagnostic`.

## Least-Privilege Permission Profiles

Inspect either profile locally at any time:

```sh
code-mower github-app profile-check --profile shadow --json
code-mower github-app profile-check --profile active --json
```

| GitHub App Permission | `shadow` Profile (Default) | `active` Profile | Notes |
| --- | --- | --- | --- |
| Metadata (`metadata`) | Read-only | Read-only | Mandatory GitHub App baseline |
| Pull requests (`pull_requests`) | Read-only | Read-only | Client strips `patch` and `diff_hunk` at HTTP boundary |
| Issues (`issues`) | Read-only | Read-only | PR label/comment metadata only |
| Checks (`checks`) | Read-only | Read-only (optional Write for future check-run mode) | Reads CI and dedicated reviewer App check-run conclusions |
| Commit statuses (`statuses`) | Read-only | **Read and write** | Idempotent `code-mower/gate` status publication (`post_bounded_status`) |
| Actions (`actions`) | **No access** (default) / optional Read-only (`--actions-read`) | **No access** (default) / optional Read-only (`--actions-read`) | Omit for the strict minimal 4-permission profile with dedicated external reviewer Apps; opt in to read-only `actions: read` only if attesting legacy `local-audit-publication.yml` workflow comments via `/actions/runs/{run_id}` + `/jobs`. `actions: write` is **always forbidden**. |
| Contents (`contents`) | **No access** | **No access** | **Forbidden** in both profiles; prevents clones, pushes, and merges |
| Administration / Workflows / Secrets | **No access** | **No access** | **Forbidden** in both profiles |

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
| `CODE_MOWER_GITHUB_APP_SLUG` | For `active` | Required for `active` deployments (optional/unused in `shadow`); GitHub App URL slug (or pass `--app-slug`, e.g. `code-mower-gate`) used to derive `<app-slug>[bot]` for cross-restart commit-status idempotence so scheduled `reconcile --once` runs skip unchanged `code-mower/gate` statuses |
| `CODE_MOWER_GITHUB_APP_INSTALLATION_ID` | Yes | Numeric Installation ID |
| `CODE_MOWER_GITHUB_APP_PRIVATE_KEY` or `CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE` | Yes | RSA PEM private key content (secret env) or mounted file path |
| `CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST` | Yes | Comma-separated `owner/repo` list (empty fails closed) |
| `CODE_MOWER_GITHUB_APP_PROFILE` | No | `shadow` (default, read-only) or `active` |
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

Build and run the non-root, zero-disk-persistence container using [docker/gate.Dockerfile](../docker/gate.Dockerfile) from the repository root (or an extracted source distribution / materialized package directory containing `docker/gate.Dockerfile` and `pyproject.toml`). Because the container runs as non-root UID/GID `10001:10001`, ensure any bind-mounted mode-`0400` private key file is readable by that user (`chown 10001:10001 /path/to/app-key.pem && chmod 0400 /path/to/app-key.pem`), mounted via a runtime secret manager or Docker secret (`uid=10001,mode=0400`), or injected from a secret store via `CODE_MOWER_GITHUB_APP_PRIVATE_KEY`:

```sh
docker build -f docker/gate.Dockerfile -t code-mower-github-app:local .

# Single-shot shadow verification with read-only root filesystem:
docker run --rm --read-only \
  -e CODE_MOWER_GITHUB_APP_ID="$APP_ID" \
  -e CODE_MOWER_GITHUB_APP_INSTALLATION_ID="$INSTALL_ID" \
  -e CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST="owner/repo" \
  -e CODE_MOWER_GITHUB_APP_PROFILE="shadow" \
  -v /path/to/app-key.pem:/run/secrets/github-app.pem:ro \
  -e CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE="/run/secrets/github-app.pem" \
  code-mower-github-app:local reconcile --once --json

# Resident webhook + polling server (portable across Cloud Run, Fly.io, ECS, K8s, Docker):
docker run --rm --read-only -p 8080:8080 \
  -e CODE_MOWER_GITHUB_APP_ID="$APP_ID" \
  -e CODE_MOWER_GITHUB_APP_SLUG="$APP_SLUG" \
  -e CODE_MOWER_GITHUB_APP_INSTALLATION_ID="$INSTALL_ID" \
  -e CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST="owner/repo" \
  -e CODE_MOWER_GITHUB_APP_PROFILE="active" \
  -e CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET="$WEBHOOK_SECRET" \
  -v /path/to/app-key.pem:/run/secrets/github-app.pem:ro \
  -e CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE="/run/secrets/github-app.pem" \
  code-mower-github-app:local serve --host 0.0.0.0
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
