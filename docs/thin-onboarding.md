# Thin 1-File Onboarding (<3 Minutes)

Adopt Code Mower's merge gate with **1 thin workflow** (`.github/workflows/code-mower.yml`) — zero `tools/*.py` mirrors or 14-workflow sprawl. See [install.md](install.md) for CLI installation; the reusable workflow ref pin is upgraded independently.

> **v2 thin (recommended) vs legacy v1 `--profile thin`:** On clean repositories in `v2.2.0`, run `code-mower init --preset <solo|team|regulated> --thin` (with `--apply` after preview) to write `.code-mower/policy.yml` plus the single thin `.github/workflows/code-mower.yml` caller (or omit `--thin` for [zero-workflow cloud onboarding](v2-zero-workflow-onboarding.md)). Legacy `--profile thin` (below, deprecated in `v2.2.0`) installs `.github/workflows/code-mower.yml`, minimal `code-mower.yml`, and `.code-mower/AGENT_RULES.md` without `local-cli-audit.yml` or labelers for external/direct publishers. For **GitHub-Actions-dispatched Mac Studio runners**, use `code-mower init --legacy-v1 --profile recommended` + `code-mower runners add` ([self-hosted-mac-runner.md](self-hosted-mac-runner.md)), or prefer `code-mower worker` with the Hosted Cloud Gate.

## v2 Thin Setup (Recommended)

```sh
code-mower init --preset team --thin
code-mower init --preset team --thin --apply
code-mower policy validate
```

Commit `.code-mower/policy.yml` and `.github/workflows/code-mower.yml`.
`init --preset <solo|team|regulated> --thin` is Cloud-Gate-backed
(`gate_publisher: cloud_app` in both files), so install the Hosted GitHub App
to publish `code-mower/gate` and protect the default branch following
[v2 Zero-Workflow Onboarding](v2-zero-workflow-onboarding.md) and
[GitHub App Setup](github-app-setup.md). For an Actions-hosted thin gate
(which requires root `code-mower.yml` on the default branch), use the legacy v1
`--profile thin` flow below.

## Legacy v1 3-Step Onboarding Flow (`--profile thin`)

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
