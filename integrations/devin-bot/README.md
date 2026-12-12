# Code Mower Devin Bot Companion

Run **Devin** as an autonomous Code Mower builder in under 3 minutes while keeping review and merge authority strictly external.

## Separation of Duties

```text
Devin Bot (builder) -> PR with CODE_MOWER_BUILDER:devin + builder:devin
  -> External Claude + Codex auditors (GitHub Actions / trusted runners)
  -> code-mower/gate (enforces consensus + green CI) -> Merge
```

- **Devin Bot owns building only:** implementing scoped PRs, running advisory preflight, waking on `codex-audit-blocked` / `claude-audit-blocked`, fixing findings, and pushing updates.
- **External systems own authority:** Claude and Codex run outside Devin's workspace with author-exclusion, and `code-mower/gate` is the sole merge gate. Initial audits require `needs-claude-audit` and `needs-codex-audit` (applied via the repo's trusted dispatcher or maintainer when automatic branch-prefix labeling does not apply).
- **No self-elevation:** Devin never self-audits, never mutates audit labels, never self-approves, and never bypasses branch protection (`--admin`).

## 3-Minute Setup

1. **Register Devin's builder identity & local preflight reviewers** (initial install: [docs/install.md](../../docs/install.md)):
   ```bash
   code-mower agent setup --builder devin
   ```
   Optional (PyPI-managed installs only; run separately since editable installs reject `self-update`): `code-mower self-update`.
   Because post-commit `code-mower preflight --lane auto` (`PREFLIGHT_LANE=auto`) requires **both** independent local reviewer CLIs (`claude` and `codex`) installed and authenticated, provision both in Devin's workspace — or, for single-reviewer workspaces, change `post_commit_env.PREFLIGHT_LANE` in the deployed trigger to `claude` or `codex` (matching `--lane claude` / `--lane codex`).
2. **Load the Playbook:** Copy [playbook.md](playbook.md) into Devin; it defers to each repo's `.code-mower/AGENT_RULES.md`.
3. **Configure Bot Triggers:** Adapt [bot-trigger.example.json](bot-trigger.example.json) to wake on `codex-audit-blocked` / `claude-audit-blocked` for `builder:devin` PRs targeting the default branch and run scheduled CLI updates. **Prerequisites:** configure both Claude and Codex audit lanes with `driver: local_cli` in `code-mower.yml` before running a **coordinated default-branch upgrade** via `code-mower upgrade` (installing/refreshing the audit request/runner workflows, `.github/workflows/local-audit-publication.yml`, audit labeler workflows, and gate workflow together, reviewed and validated with `actionlint` per [docs/upgrade-existing-repo.md](../../docs/upgrade-existing-repo.md); verify the generated audit request and runner workflows include both lanes, since non-`local_cli` lanes cannot publish attested workflow findings and their blocks require manual handling — and installing `local-audit-publication.yml` alone with older labelers will not apply `<lane>-audit-blocked`), provision a self-hosted `code-mower-audit` runner with Claude/Codex CLIs, set repo variable `CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED=true`, enable `publication.include_structured_findings: true` in `code-mower.yml` (see [docs/local-audit-runner.md](../../docs/local-audit-runner.md)), and grant `Actions: read` on private repos so Devin can verify publication run/receipt jobs (direct-comment repos without verified publication — including context-bound Claude or Codex audits, which `audit_publication.py` rejects and require manual handling — escalate on every blocked audit); if disabled, truncated, or unverified, Devin stops and escalates to the maintainer. For GitHub Actions-backed companion triggers, run credentialed wakeups strictly from a **trusted default-branch workflow** (`pull_request_target` on `labeled`, or an external bot webhook platform — **never** a `pull_request` workflow that executes the PR branch's workflow file with secrets), keep verifier and push credentials strictly isolated out of any job that executes PR code, and note that `GITHUB_TOKEN`-applied `<lane>-audit-blocked` labels do not start downstream Actions workflows, so configure an event-generating App token (`CODE_MOWER_APP_ID` / `CODE_MOWER_APP_PRIVATE_KEY`) or `DISPATCH_TOKEN` while preserving quiet-write token boundaries — the generated labeler injects only the single secret selected in the workflow (`*_LABEL_TOKEN` when configured, otherwise `DISPATCH_TOKEN`, with no runtime fallback from `*_LABEL_TOKEN` to `DISPATCH_TOKEN`), and if that selected secret is empty and no App token is available, blocked-label writes fall back to `GITHUB_TOKEN`; populate the exact secret referenced in the generated labeler workflow (or configure the App) so `<lane>-audit-blocked` additions use an event-generating credential while keeping label removals and `<lane>-audit-done` writes quiet. Because a blocked verdict removes `needs-claude-audit` / `needs-codex-audit` and the local audit workflow only re-runs on `synchronize` when `needs-*-audit` is present, also include both lanes' `review_hygiene` clear-stale workflows in the setup (or configure an explicit trusted rearm path) alongside an event-generating push token (GitHub App token or PAT) so fix-round pushes automatically clear stale blocked labels and rearm audits.

## Files & Upgrade Boundary

- [playbook.md](playbook.md) — Devin Playbook (provenance, preflight, blocked-audit fix rounds, guardrails).
- [bot-trigger.example.json](bot-trigger.example.json) — Declarative triggers for audit wakeups and weekly/release `code-mower self-update`.
- **Upgrades:** Run `code-mower self-update` (PyPI-managed installs) and `code-mower agent setup --builder devin` as separate steps. Repo workflows (`.github/workflows/`) upgrade centrally via `code-mower upgrade` — never per-agent workflow PRs.
