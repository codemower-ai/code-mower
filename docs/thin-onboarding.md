# Thin 1-File Onboarding (<3 Minutes)

Adopt Code Mower's merge gate with **1 thin workflow** (`.github/workflows/code-mower.yml`), minimal `code-mower.yml`, and `.code-mower/AGENT_RULES.md` — zero `tools/*.py` mirrors and zero 14-workflow sprawl. Install the CLI via [install.md](install.md).

> **Choosing `--profile thin` vs `--profile recommended`:** `--profile thin` installs **only** `.github/workflows/code-mower.yml` (no `local-cli-audit.yml`, `local-audit-publication.yml`, or labelers). Use it when an external/direct publisher posts both verdicts and labels. For **GitHub-Actions-dispatched Mac Studio runner audits**, use `code-mower init --profile recommended` + `code-mower runners add` ([self-hosted-mac-runner.md](self-hosted-mac-runner.md)).

## 3-Step Onboarding Flow

### 1. Install `code-mower-gate` GitHub App
1. Install `code-mower-gate` on `owner/repo` ([github-app-setup.md](github-app-setup.md)) and verify: `code-mower github-app profile-check --profile active --json`.
2. Add secrets `CODE_MOWER_APP_ID` and `CODE_MOWER_APP_PRIVATE_KEY` (plus optional `CODE_MOWER_GATE_AUTOMERGE_TOKEN` / `DISPATCH_TOKEN` for auto-merge).

### 2. Connect an External or Direct Publisher (Verdict + Label)
`code-mower/gate` **always** requires both a current passing verdict comment and the lane's `*-audit-done` label (ordinary issue comments do not trigger `.github/workflows/code-mower.yml`):
- **Direct local publisher (BYOK):** `code-mower codex-audit --publication direct` / `code-mower claude-audit --publication direct` ([local-audit-runner.md](local-audit-runner.md)) post only the verdict comment. You must **also** apply `codex-audit-done` / `claude-audit-done` (even when dispatching manually), trust the publisher login(s) in `CODEX_BOT_AUTHORS` / `CLAUDE_AUDIT_BOT_AUTHORS`, and run `gh workflow run code-mower.yml -f pr_number=<N>` if your token does not re-trigger `labeled` (or use `--profile recommended` for automated labelers).
- **External GitHub App / Cloud publisher:** Post both verdict comment and `*-audit-done` / `*-audit-blocked` label with an event-generating token (triggering `pull_request_target: [labeled]` on same-repo PRs), and trust its login(s) in `CODEX_BOT_AUTHORS` / `CLAUDE_AUDIT_BOT_AUTHORS`.
- **Fork PRs:** The thin caller skips `pull_request_target` for fork PRs; publishers must both apply the result label and explicitly dispatch `gh workflow run code-mower.yml -f pr_number=<N>`.

### 3. Generate, Commit, and Protect Default Branch
```sh
code-mower init --profile thin --dry-run
code-mower init --profile thin --apply --output-dir .code-mower.generated
cp .code-mower.generated/code-mower.yml code-mower.yml
mkdir -p .github/workflows .code-mower
cp .code-mower.generated/.github/workflows/code-mower.yml .github/workflows/code-mower.yml
cp .code-mower.generated/.code-mower/AGENT_RULES.md .code-mower/AGENT_RULES.md
code-mower config validate code-mower.yml
```
1. Set `repositories[0].slug` and `owner_surface.owner_login` in `code-mower.yml`, link `.code-mower/AGENT_RULES.md` from `AGENTS.md` / `CLAUDE.md`, and commit those 3 files.
2. Require `code-mower/gate` on the default branch in GitHub **Settings -> Branches** from **Any source** (`app_id: null`, never pinned to GitHub Actions), then verify with `code-mower doctor --adoption --repo owner/repo`.

## Upgrading the Pinned Ref
Run `code-mower upgrade --pin v1.9.0 --dry-run` ([upgrade-existing-repo.md](upgrade-existing-repo.md)).
