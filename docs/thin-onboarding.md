# Thin 1-File Onboarding (<3 Minutes)

Adopt Code Mower's merge gate with **1 thin workflow** (`.github/workflows/code-mower.yml`), minimal `code-mower.yml`, and `.code-mower/AGENT_RULES.md` — zero `tools/*.py` mirrors or 14-workflow sprawl. Install `code-mower` from a checkout/source that includes `--profile thin` until a release containing it is published (see [install.md](install.md) for general CLI install; the reusable workflow ref pin is upgraded independently).

> **Thin vs recommended:** `--profile thin` installs **only** `.github/workflows/code-mower.yml` (no `local-cli-audit.yml` or labelers) for external/direct publishers. For **GitHub-Actions-dispatched Mac Studio runners**, use `code-mower init --profile recommended` + `code-mower runners add` ([self-hosted-mac-runner.md](self-hosted-mac-runner.md)).

## 3-Step Onboarding Flow

### 1. Configure Optional Workflow GitHub App Secrets
1. For dedicated `code-mower/gate` attribution, install a GitHub App on `owner/repo` with **`Actions: read`**, **`Contents: read`**, **`Issues: write`**, **`Pull requests: write`**, and **`Commit statuses: write`**, and add `CODE_MOWER_APP_ID` + `CODE_MOWER_APP_PRIVATE_KEY` secrets (plus optional `CODE_MOWER_GATE_AUTOMERGE_TOKEN` / `DISPATCH_TOKEN` for auto-merge); or omit those App secrets (or pass `--no-use-github-app-token`) to fall back to `GITHUB_TOKEN`.

### 2. Connect an External or Direct Publisher (Verdict + Label + Rerun)
`code-mower/gate` requires both a current passing verdict comment and the lane's `*-audit-done` label (PR `issue_comment` `created`/`edited`/`deleted` events recompute the gate automatically):
- **Direct local publisher (BYOK):** `code-mower codex-audit --repo owner/repo --pr <N> --publication direct` / `code-mower claude-audit --repo owner/repo --pr <N> --publication direct` ([local-audit-runner.md](local-audit-runner.md)) post only the verdict comment; also apply `codex-audit-done` / `claude-audit-done`, trust the publisher login(s) in `CODEX_BOT_AUTHORS` / `CLAUDE_AUDIT_BOT_AUTHORS`, and dispatch `gh workflow run code-mower.yml -f pr_number=<N>` if your token does not emit downstream events (or use `--profile recommended` for automated labelers).
- **External GitHub App / Cloud publisher:** Post both verdict comment and `*-audit-done` / `*-audit-blocked` label, trust its login(s) in `CODEX_BOT_AUTHORS` / `CLAUDE_AUDIT_BOT_AUTHORS`, and dispatch `gh workflow run code-mower.yml -f pr_number=<N>` whenever a downstream `labeled`/`issue_comment` event is not guaranteed (e.g. non-event-generating tokens, label-only fix-round updates where `*-audit-done` is already present, or fork PRs where `pull_request_target` is skipped).

### 3. Generate, Provision Labels, Commit, and Protect Default Branch
```sh
code-mower init --profile thin --dry-run
code-mower init --profile thin --repo owner/repo --apply --output-dir .code-mower.generated
mkdir -p .github/workflows .code-mower && cp .code-mower.generated/code-mower.yml code-mower.yml && cp .code-mower.generated/.github/workflows/code-mower.yml .github/workflows/code-mower.yml && cp .code-mower.generated/.code-mower/AGENT_RULES.md .code-mower/AGENT_RULES.md
code-mower config validate code-mower.yml
```
1. `--repo owner/repo --apply` provisions required audit/gate labels via `gh`. Set `repositories[0].slug` and `owner_surface.owner_login` in `code-mower.yml`, link `.code-mower/AGENT_RULES.md` from `AGENTS.md` / `CLAUDE.md`, and commit those 3 files.
2. Require `code-mower/gate` on the default branch in GitHub **Settings -> Branches** from **Any source** (`app_id: null`), verify with `code-mower doctor --adoption --profile thin --repo owner/repo`, and upgrade the pinned ref via `code-mower upgrade --pin <vX.Y.Z> --dry-run` ([upgrade-existing-repo.md](upgrade-existing-repo.md)).
