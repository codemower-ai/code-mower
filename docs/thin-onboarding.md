# Thin 1-File Onboarding (<3 Minutes)

Adopt Code Mower's revision-bound merge gate with **1 thin workflow file** (`.github/workflows/code-mower.yml`), a minimal `code-mower.yml`, and `.code-mower/AGENT_RULES.md` — **zero** `tools/*.py` mirrors and **zero** 14-workflow sprawl. Install the CLI first via [install.md](install.md).

> **Choosing `--profile thin` vs `--profile recommended`:** `--profile thin` installs **only** `.github/workflows/code-mower.yml` (omitting `local-cli-audit.yml` and `local-audit-publication.yml`). Use it when verdicts and labels are published externally (direct local publishers, external GitHub Apps, or Hosted Cloud Gate). For **GitHub-Actions-dispatched Mac Studio runner audits** (`Code Mower Local CLI Audits`), use `code-mower init --profile recommended` + `code-mower runners add` ([self-hosted-mac-runner.md](self-hosted-mac-runner.md)).

## 3-Step Onboarding Flow

### 1. Install `code-mower-gate` GitHub App

1. Install `code-mower-gate` on `owner/repo` ([github-app-setup.md](github-app-setup.md)) and verify permissions:
   ```sh
   code-mower github-app profile-check --profile active --json
   ```
2. Add repository secrets `CODE_MOWER_APP_ID` and `CODE_MOWER_APP_PRIVATE_KEY` (plus optional `CODE_MOWER_GATE_AUTOMERGE_TOKEN` / `DISPATCH_TOKEN` for head-pinned auto-merge).

### 2. Connect an External or Direct Audit Publisher

Configure a publisher to post cross-vendor verdicts and apply `<lane>-audit-done` / `<lane>-audit-blocked` labels (triggering `.github/workflows/code-mower.yml` via `pull_request_target` / `workflow_dispatch`):

- **Direct local publisher (BYOK):** Run `code-mower codex-audit --publication direct` and `code-mower claude-audit --publication direct` ([local-audit-runner.md](local-audit-runner.md)), and add the publisher login(s) to repository variables `CODEX_BOT_AUTHORS` / `CLAUDE_AUDIT_BOT_AUTHORS`.
- **External GitHub App / Cloud publisher:** Grant comment + label permissions using an event-generating token so `pull_request_target: [labeled]` triggers `.github/workflows/code-mower.yml`, and trust its login(s) in `CODEX_BOT_AUTHORS` / `CLAUDE_AUDIT_BOT_AUTHORS`.

### 3. Generate, Commit, and Protect the Default Branch

```sh
code-mower init --profile thin --dry-run
code-mower init --profile thin --apply --output-dir .code-mower.generated
cp .code-mower.generated/code-mower.yml code-mower.yml
mkdir -p .github/workflows .code-mower
cp .code-mower.generated/.github/workflows/code-mower.yml .github/workflows/code-mower.yml
cp .code-mower.generated/.code-mower/AGENT_RULES.md .code-mower/AGENT_RULES.md
code-mower config validate code-mower.yml
```

1. Set `repositories[0].slug` and `owner_surface.owner_login` in `code-mower.yml`, point `AGENTS.md` / `CLAUDE.md` to `.code-mower/AGENT_RULES.md`, and commit those 3 files.
2. In GitHub **Settings -> Branches**, require the `code-mower/gate` status check on the default branch from **Any source** (`app_id: null` — never pinned to GitHub Actions), then verify with `code-mower doctor --adoption --repo owner/repo`.

## Upgrading the Pinned Reusable Ref

```sh
code-mower upgrade --pin v1.9.0 --dry-run
```

See [upgrade-existing-repo.md](upgrade-existing-repo.md) for upgrade and drift guidance.
