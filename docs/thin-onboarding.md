# Thin 1-File Onboarding (<3 Minutes)

Adopt Code Mower's revision-bound merge gate with **1 thin workflow file** (`.github/workflows/code-mower.yml`), a minimal `code-mower.yml`, and canonical `.code-mower/AGENT_RULES.md` — **zero** copied `tools/*.py` mirrors and **zero** legacy 14-workflow sprawl. Install the CLI first via [install.md](install.md).

## 3-Step Onboarding Flow

### 1. Install the `code-mower-gate` GitHub App

1. Install the `code-mower-gate` GitHub App on `owner/repo` using the least-privilege permissions in [github-app-setup.md](github-app-setup.md).
2. Check the active permission profile locally:
   ```sh
   code-mower github-app profile-check --profile active --json
   ```
3. Add repository secrets `CODE_MOWER_APP_ID` and `CODE_MOWER_APP_PRIVATE_KEY` (plus optional `CODE_MOWER_GATE_AUTOMERGE_TOKEN` / `DISPATCH_TOKEN` for head-pinned auto-merge).

### 2. Connect a BYOK/Managed or Mac Studio Runner

- **BYOK / Managed runner:** Configure provider credentials for your merge-authority reviewer lanes (`codex`, `claude_audit`) and verify readiness via [local-audit-runner.md](local-audit-runner.md).
- **Mac Studio / self-hosted runner:** Onboard a self-hosted runner with `code-mower runners add --repo owner/repo --name mac-audit-1 --dry-run` (see [self-hosted-mac-runner.md](self-hosted-mac-runner.md)).

### 3. Run `code-mower init --profile thin` and Commit

```sh
code-mower init --profile thin --dry-run
code-mower init --profile thin --apply --output-dir .code-mower.generated
cp .code-mower.generated/code-mower.yml code-mower.yml
mkdir -p .github/workflows .code-mower
cp .code-mower.generated/.github/workflows/code-mower.yml .github/workflows/code-mower.yml
cp .code-mower.generated/.code-mower/AGENT_RULES.md .code-mower/AGENT_RULES.md
code-mower config validate code-mower.yml
code-mower doctor --adoption --repo owner/repo
```

Set `repositories[0].slug` and `owner_surface.owner_login` in `code-mower.yml`, point `AGENTS.md` / `CLAUDE.md` to `.code-mower/AGENT_RULES.md`, and commit those 3 files.

## Generated Footprint (3 Files Total)

- `.github/workflows/code-mower.yml` — single thin caller invoking `codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@<pin>` with `use_github_app_token: true`.
- `code-mower.yml` — minimal Hosted Cloud Gate + cross-vendor audit policy (`merge_authority_excludes_author: true`, `profiles.thin`).
- `.code-mower/AGENT_RULES.md` — canonical builder provenance, preflight, and PR conventions.

## Upgrading the Pinned Reusable Ref

```sh
code-mower upgrade --pin v1.9.0 --dry-run
```

See [upgrade-existing-repo.md](upgrade-existing-repo.md) for full upgrade and drift guidance.
