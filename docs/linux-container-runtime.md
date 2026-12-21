# Linux Container Runtime And Compose Pilot

This guide is the canonical installation, verification, and operations reference
for the minimal, non-root Linux container runtime (`docker/runtime.Dockerfile`),
local Compose pilot (`docker/compose.yaml`), and `code-mower doctor --container`
readiness diagnostics.

The container runtime packages Code Mower for a single-tenant Linux host without
including an active mutation loop or unattended merge execution. It uses distinct
files (`docker/runtime.Dockerfile` and `docker/compose.yaml`) alongside the
separate DB-free GitHub App evaluator image (`docker/gate.Dockerfile`). Authority,
fencing, and privacy rules remain governed by
[Operator contract v1](operator-contract-v1.md).

## Operational postures

Choose one explicit posture via `--posture` or `CODE_MOWER_POSTURE` (and the
matching Compose profile):

| Posture | Compose profile | Network & credentials | Write boundary | Intended use |
| --- | --- | --- | --- | --- |
| `demonstrator` | `demonstrator` | Offline-safe by default; zero credentials required | Zero remote mutations (`CODE_MOWER_WRITES_ENABLED=false`) | Clean-host build, healthcheck, restart, upgrade, rollback, and destroy rehearsals |
| `shadow` | `shadow` | Outbound HTTPS to GitHub API; read-only runtime token or GitHub App credentials recommended | Zero remote mutations (`CODE_MOWER_WRITES_ENABLED=false`) | Observing repository and PR state without mutating GitHub |
| `active-supervised` | `active-supervised` | Outbound HTTPS and explicit runtime GitHub App or scoped token credentials required | Human approval and merge mandatory; no active mutation loop is shipped in this runtime package | Verifying production-like supervised deployment readiness before enabling higher layers |

Any attempt to set `CODE_MOWER_WRITES_ENABLED=true` or
`CODE_MOWER_ALLOW_MUTATIONS=true` in `demonstrator` or `shadow` posture fails
`code-mower doctor --container` closed.

## Security and privacy boundary

- **Non-root execution:** The image creates and runs as fixed UID/GID `10001:10001`
  (`codemower`) with `read_only: true`, `cap_drop: [ALL]`, and
  `security_opt: [no-new-privileges:true]` in Compose.
- **Durable state ownership:** Persistent state lives exclusively under
  `/var/lib/code-mower` (owned by `10001:10001`, mode `0750` or `0700`, named
  volume `code_mower_data`), with both `CODE_MOWER_DATA_DIR` and
  `CODE_MOWER_STATE_DIR` defaulting to `/var/lib/code-mower`. If
  `CODE_MOWER_STATE_DIR` is overridden independently, `code-mower doctor
  --container` validates both directories with the same ownership, mode, and
  writability checks. Ephemeral scratch paths use bounded `tmpfs` mounts.
- **Runtime secret injection only:** Supply GitHub or provider credentials at
  runtime through environment variables (env-only deployments use
  `docker/compose.yaml` directly without needing any host secrets directory) or
  regular, non-symlink, `0400`/`0600`/`0440` mounted files under `/run/secrets`
  by layering the optional `docker/compose.secrets.yaml` override:

  ```bash
  CODE_MOWER_SECRETS_DIR=/path/to/secrets \
    docker compose -f docker/compose.yaml -f docker/compose.secrets.yaml \
      --profile shadow up -d
  ```

  Reference mounted files via `*_FILE` variables (for example
  `GITHUB_TOKEN_FILE=/run/secrets/github_token`,
  `CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE=/run/secrets/github_app.pem` alongside
  `CODE_MOWER_GITHUB_APP_ID` and numeric `CODE_MOWER_GITHUB_APP_INSTALLATION_ID`,
  `OPENAI_API_KEY_FILE=/run/secrets/openai_api_key`,
  `CODEX_API_KEY_FILE=/run/secrets/codex_api_key`,
  `ANTHROPIC_API_KEY_FILE=/run/secrets/anthropic_api_key`).
  The container entrypoint (`python -m code_mower.container_entrypoint`)
  validates and hydrates `GITHUB_TOKEN_FILE` and provider `*_FILE` variables
  into their runtime environment variables (`GITHUB_TOKEN`, `OPENAI_API_KEY`,
  `CODEX_API_KEY`, `ANTHROPIC_API_KEY`) in memory before `exec`ing
  `code_mower.cli` (failing closed on missing, symlink, overly permissive,
  empty, or ambiguous `VAR` + `VAR_FILE` configurations), while leaving
  `CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE` intact for direct consumption by
  `code_mower.github_app`. For GitHub Enterprise endpoints, configure
  `CODE_MOWER_GITHUB_APP_API_BASE_URL` (the same HTTPS base URL variable read
  by `code_mower.github_app`).
  Never bake tokens, private keys, personal host paths, or local OAuth state
  (`~/.codex/auth.json`, `~/.claude/.credentials.json`, `~/.config/gh/hosts.yml`,
  `~/.netrc`, `~/.ssh/id_*`) into images.
- **Base observation tools vs explicit provider CLIs:** The base runtime image
  installs `ca-certificates`, `gh`, `git`, and `ripgrep` so `shadow` and
  `active-supervised` repository/PR observation works out of the box (and
  `code-mower doctor --container` validates `gh` availability in those
  postures). Provider CLIs (`codex`, `claude`) are not baked into the base
  runtime image; mount or inject only the executables required by your selected
  profile into `/opt/code-mower/providers/bin`.
- **Graceful shutdown:** Both the Dockerfile and Compose configuration use
  `STOPSIGNAL SIGTERM` with a 30-second grace period.
- **Privacy-safe diagnostics:** `code-mower doctor --container` never prints
  secret values, tokens, private keys, or personal host paths in text or JSON
  output.

## Image pinning and rebuild consistency

`docker/runtime.Dockerfile` pins Python build and runtime dependencies explicitly
(`setuptools==80.9.0`, `PyYAML==6.0.3`, `packaging==26.3`, installed with
`--no-build-isolation --no-deps`) on top of `python:3.12.10-slim-bookworm`.

Because a mutable base tag (`python:3.12.10-slim-bookworm`) and upstream Debian
`apt` repositories can advance over time, the default build provides a consistent
minimal baseline rather than bit-for-bit date-independent OS packages. For
strict reproducible or air-gapped production deployments:

1. Pin the base image by immutable digest when building:

   ```bash
   CODE_MOWER_PYTHON_IMAGE=python:3.12.10-slim-bookworm@sha256:<verified-digest> \
     CODE_MOWER_IMAGE=code-mower-runtime:v2.2.0 \
     docker compose -f docker/compose.yaml --profile demonstrator build
   ```

2. Use a snapshot-backed or internal Debian `apt` mirror if rebuilding from
   source, and promote or roll back previously qualified releases by immutable
   image digest (`CODE_MOWER_IMAGE=registry.example/code-mower-runtime@sha256:<digest>`).

## Clean Linux host lifecycle rehearsal

Run these commands from the repository root on a clean Linux host with Docker
Engine and Docker Compose v2. The `v2.2.0-rc1` and `v2.2.0-rc2` tags below are
placeholder local tags illustrating an upgrade and rollback rehearsal between
two pinned image tags:

### 1. Build a pinned image tag

```bash
CODE_MOWER_IMAGE=code-mower-runtime:v2.2.0-rc1 \
  docker compose -f docker/compose.yaml --profile demonstrator build
```

### 2. Start the Compose service

```bash
CODE_MOWER_IMAGE=code-mower-runtime:v2.2.0-rc1 \
  docker compose -f docker/compose.yaml --profile demonstrator up -d
```

### 3. Verify health and readiness diagnostics

```bash
docker compose -f docker/compose.yaml --profile demonstrator ps
docker compose -f docker/compose.yaml --profile demonstrator exec \
  operator-demonstrator python -m code_mower.container_entrypoint doctor --container --json
```

The built-in container `HEALTHCHECK` uses the package-name-independent entrypoint:

```bash
python -m code_mower.container_entrypoint doctor --container --healthcheck
```

`--healthcheck` runs fast local checks (non-root execution, durable volume
ownership and writability, system UTC clock bounds, posture invariants, and
hygiene checks) and skips outbound network probing unless `--online` is passed.

### 4. Restart and confirm durable volume survival

```bash
docker compose -f docker/compose.yaml --profile demonstrator restart
docker compose -f docker/compose.yaml --profile demonstrator exec \
  operator-demonstrator python -m code_mower.container_entrypoint doctor --container --healthcheck
```

### 5. Upgrade to a newer pinned image tag

```bash
CODE_MOWER_IMAGE=code-mower-runtime:v2.2.0-rc2 \
  docker compose -f docker/compose.yaml --profile demonstrator build
CODE_MOWER_IMAGE=code-mower-runtime:v2.2.0-rc2 \
  docker compose -f docker/compose.yaml --profile demonstrator up -d --no-build
```

### 6. Roll back to the previous image tag

```bash
CODE_MOWER_IMAGE=code-mower-runtime:v2.2.0-rc1 \
  docker compose -f docker/compose.yaml --profile demonstrator up -d --no-build
```

The named volume `code_mower_data` remains attached across restart, upgrade, and
rollback.

### 7. Destroy the pilot stack and volume

```bash
docker compose -f docker/compose.yaml --profile demonstrator down -v
```

## Profile-scoped provider diagnostics

Select the provider profile with `--profile` or `CODE_MOWER_CONTAINER_PROFILE`:

- `metadata-only` (default): requires no provider CLIs or API credentials and
  emits zero warnings for absent `codex` or `claude` tools.
- `codex`: validates only `codex` CLI and Codex runtime credentials
  (`OPENAI_API_KEY` / `CODEX_API_KEY` or `*_FILE`); absent Claude tools emit no
  warnings.
- `claude`: validates only `claude` CLI and Claude runtime credentials
  (`ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN` or `*_FILE`); absent Codex
  tools emit no warnings.
- `both` (alias `recommended`): validates both `codex` and `claude`.

In `demonstrator` and `shadow` postures, missing selected provider tools degrade
to warnings; in `active-supervised`, missing selected providers fail closed.

Example shadow verification with only Codex enabled:

```bash
CODE_MOWER_CONTAINER_PROFILE=codex \
  docker compose -f docker/compose.yaml --profile shadow exec \
  operator-shadow python -m code_mower.container_entrypoint doctor --container --profile codex --posture shadow --json
```

## Configurable Linux self-hosted runner labels

Existing repositories that do not set `owner_surface.local_audit_runner_labels`
continue to generate macOS self-hosted workflows byte-for-byte identically
(`runs-on: [self-hosted, macOS, code-mower-audit]`).

To target a Linux self-hosted audit runner (or containerized Linux runner), set
`owner_surface.local_audit_runner_labels` and `owner_surface.lane_runner_labels`
in `code-mower.yml` and regenerate workflows with `code-mower init`:

```yaml
owner_surface:
  local_audit_runner_label: code-mower-linux-audit
  local_audit_runner_labels:
    - self-hosted
    - linux
    - x64
    - code-mower-linux-audit
  lane_runner_labels:
    - self-hosted
    - linux
    - x64
    - code-mower-linux-lane
```

`code-mower doctor --runner` automatically skips macOS LaunchAgent checks on
Linux and verifies registered runner labels against the generated `runs-on`
labels.
