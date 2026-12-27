# Thin 1-File Onboarding (<3 Minutes)

In `v3.5.0`, Code Mower's standard onboarding is **zero-workflow** (`.code-mower/policy.yml` with the Hosted Cloud Gate) — zero copied workflows or `tools/*.py` mirrors. See [install.md](install.md) for CLI installation.

> **v3.5.0 zero-workflow (recommended) vs legacy thin workflows:** As of `v3.0.0`, `code-mower init --preset <solo|team|regulated>` (with `--apply` after preview) emits `.code-mower/policy.yml` (and `docs/SECURITY.md` when absent, unless `--no-security-md` is passed) for [zero-workflow cloud onboarding](v2-zero-workflow-onboarding.md). The legacy `--thin`, `--legacy-v1`, and `--profile` flags were removed from `code-mower init`. For **self-hosted workers** on Mac Studio or Linux, prefer `code-mower worker` with the Hosted Cloud Gate (or see [self-hosted-mac-runner.md](self-hosted-mac-runner.md) for legacy runner setups).

## v3 Zero-Workflow Setup (Recommended)

```sh
code-mower init --preset team --dry-run
code-mower init --preset team --apply
code-mower policy validate
```

Choose `--preset solo`, `--preset team`, or `--preset regulated`, then commit
`.code-mower/policy.yml` (and `docs/SECURITY.md` if kept). Zero-workflow onboarding is Cloud-Gate-backed
(`gate_publisher: cloud_app`), so install the Hosted GitHub App to publish
`code-mower/gate` and protect the default branch following
[v2 Zero-Workflow Onboarding](v2-zero-workflow-onboarding.md) and
[GitHub App Setup](github-app-setup.md).

## Maintaining Or Migrating Legacy Thin Setups

Repositories that already committed a legacy thin `.github/workflows/code-mower.yml`
caller and root `code-mower.yml` (from v1/v2 releases) can keep validating
existing config or migrate to zero-workflow Cloud Gate without regenerating
legacy workflows:

### 1. Optional Workflow GitHub App Secrets (Legacy Actions Gate)
1. For dedicated `code-mower/gate` attribution on a retained Actions-hosted thin gate, install a GitHub App on `owner/repo` with **`Actions: read`**, **`Contents: read`**, **`Issues: write`**, **`Pull requests: write`**, and **`Commit statuses: write`**, and add `CODE_MOWER_APP_ID` + `CODE_MOWER_APP_PRIVATE_KEY` secrets (plus optional `CODE_MOWER_GATE_AUTOMERGE_TOKEN` / `DISPATCH_TOKEN` for auto-merge); or omit those App secrets to fall back to `GITHUB_TOKEN`.

### 2. External or Direct Publisher Contract (Verdict + Label + Rerun)
On a retained legacy Actions-hosted gate, `code-mower/gate` requires both a current passing verdict comment and the lane's `*-audit-done` label (PR `issue_comment` `created`/`edited`/`deleted` events recompute the gate automatically):
- **Direct local publisher (BYOK):** `code-mower codex-audit --repo owner/repo --pr <N> --publication direct` / `code-mower claude-audit --repo owner/repo --pr <N> --publication direct` ([local-audit-runner.md](local-audit-runner.md)) post only the verdict comment; also apply `codex-audit-done` / `claude-audit-done`, trust the publisher login(s) in `CODEX_BOT_AUTHORS` / `CLAUDE_AUDIT_BOT_AUTHORS`, and dispatch `gh workflow run code-mower.yml -f pr_number=<N>` if your token does not emit downstream events.
- **External GitHub App / Cloud publisher:** Post both verdict comment and `*-audit-done` / `*-audit-blocked` label, trust its login(s) in `CODEX_BOT_AUTHORS` / `CLAUDE_AUDIT_BOT_AUTHORS`, and dispatch `gh workflow run code-mower.yml -f pr_number=<N>` whenever a downstream `labeled`/`issue_comment` event is not guaranteed (e.g. non-event-generating tokens, label-only fix-round updates where `*-audit-done` is already present, or fork PRs where `pull_request_target` is skipped).

### 3. Validate Existing Config or Upgrade to Zero-Workflow
```sh
code-mower config validate code-mower.yml
```
1. Require `code-mower/gate` on the default branch in GitHub **Settings -> Branches** from **Any source** (`app_id: null`), and verify a retained legacy thin setup with `code-mower doctor --adoption --profile thin --repo owner/repo`.
2. To migrate off a retained thin workflow to zero-workflow `.code-mower/policy.yml` (including updating `gate.publisher: cloud_app` and retiring or keeping `local_cli` audit lanes) or to update a pinned reusable workflow ref, follow [upgrade-existing-repo.md](upgrade-existing-repo.md).
