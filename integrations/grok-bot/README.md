# Code Mower Grok Bot Companion

Run **Grok Bot** as an autonomous Code Mower builder in under 3 minutes in a
true 3-vendor loop with independent external auditors.

## 3-Vendor Separation of Duties

```text
Grok Bot builds (CODE_MOWER_BUILDER:grok + builder:grok-bot)
  -> External Claude + Codex audit (independent Anthropic + OpenAI lanes)
  -> code-mower/gate (enforces consensus + green CI) -> Merge
```

- **Grok Bot owns building only:** writing scoped PRs, running advisory preflight, waking on `codex-audit-blocked` / `claude-audit-blocked`, fixing findings, and pushing updates.
- **External auditors stay independent:** `builder:grok-bot` (matching `code-mower.yml`) and `CODE_MOWER_BUILDER:grok` (or `CODE_MOWER_BUILDER:grok-bot`) keep Claude and Codex eligible under author-exclusion (`--builder grok` maps to `xai` / `grok-build`). Initial audits require `needs-claude-audit` and `needs-codex-audit` (applied via the repo's trusted dispatcher or maintainer when automatic branch-prefix labeling does not apply).
- **No self-elevation:** Grok Bot never self-audits, never mutates audit labels, never self-approves, and never bypasses branch protection (`--admin`).

## 3-Minute Setup

1. **Register Grok's builder identity & local preflight reviewers** (initial install: [docs/install.md](../../docs/install.md)):
   ```bash
   code-mower agent setup --builder grok
   ```
   Optional (PyPI-managed installs only; run separately since editable installs reject `self-update`): `code-mower self-update`.
   Because post-commit `code-mower preflight --lane auto` (`PREFLIGHT_LANE=auto`) requires **both** independent local reviewer CLIs (`claude` and `codex`) installed and authenticated, provision both in Grok Bot's workspace — or, for single-reviewer workspaces, change `post_commit_env.PREFLIGHT_LANE` in the deployed trigger to `claude` or `codex` (matching `--lane claude` / `--lane codex`).
2. **Attach Instructions:** Load [instructions.md](instructions.md) as your Grok Bot prompt/skill; it pairs with each repo's `.code-mower/AGENT_RULES.md`.
3. **Configure Bot Triggers:** Adapt [bot-trigger.example.json](bot-trigger.example.json) to wake on `codex-audit-blocked` / `claude-audit-blocked` for `builder:grok-bot` PRs targeting the default branch and run scheduled CLI updates. **Prerequisites:** configure both Claude and Codex audit lanes with `driver: local_cli` in `code-mower.yml` before running a **coordinated default-branch upgrade** via `code-mower upgrade` (installing/refreshing the audit request/runner workflows, `.github/workflows/local-audit-publication.yml`, audit labeler workflows, and gate workflow together, reviewed and validated with `actionlint` per [docs/upgrade-existing-repo.md](../../docs/upgrade-existing-repo.md); verify the generated audit request and runner workflows include both lanes, since non-`local_cli` lanes cannot publish attested workflow findings and their blocks require manual handling — and installing `local-audit-publication.yml` alone with older labelers will not apply `<lane>-audit-blocked`), provision a self-hosted `code-mower-audit` runner with Claude/Codex CLIs, set repo variable `CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED=true`, enable `publication.include_structured_findings: true` in `code-mower.yml` (see [docs/local-audit-runner.md](../../docs/local-audit-runner.md)), and grant `Actions: read` on private repos so Grok Bot can verify publication run/receipt jobs (direct-comment repos without verified publication — including context-bound Claude or Codex audits, which `audit_publication.py` rejects and require manual handling — escalate on every blocked audit); if disabled, truncated, or unverified, Grok Bot stops and escalates to the maintainer. For GitHub Actions-backed companion triggers, `GITHUB_TOKEN`-applied `<lane>-audit-blocked` labels do not start downstream Actions workflows, so configure an event-generating App token (`CODE_MOWER_APP_ID` / `CODE_MOWER_APP_PRIVATE_KEY`) or `DISPATCH_TOKEN` while preserving quiet-write token boundaries — because the generated labeler prefers the lane's `*_LABEL_TOKEN` or App token over `DISPATCH_TOKEN` (falling back to `GITHUB_TOKEN` if empty), verify the effective credential for `<lane>-audit-blocked` additions is event-generating while keeping label removals and `<lane>-audit-done` writes quiet. To prevent duplicate fix-round dispatch when `DISPATCH_TOKEN` is configured (the default `builder_identity.fix_round_mentions.cursor: "@cursor"` also matches `builder:grok-bot` in `.github/workflows/code-mower-fix-round-dispatch.yml`): (a) remove `cursor` from `builder_identity.fix_round_mentions` and explicitly review and delete `.github/workflows/code-mower-fix-round-dispatch.yml` **only** if no other `fix_round_mentions` rules remain (`code-mower upgrade` leaves obsolete workflows in place); (b) if other builders or Cursor (`builder:cursor`) remain configured, keep existing builder identity mappings and other builders' dispatch rules intact, narrow only the Cursor rule's label aliases to exclude `builder:grok-bot`, and explicitly skip/exclude PRs carrying `builder:grok-bot` in the Cursor rule even when `builder:cursor` or another alias also matches (for example on a `cursor/` branch prefix; never add a workflow-wide `builder:cursor`-only filter that would drop unrelated builders) — note that plain `code-mower upgrade` refuses to overwrite a customized managed workflow, so before upgrading save your `builder:grok-bot` exclusion diff, restore **only** `.github/workflows/code-mower-fix-round-dispatch.yml` to its managed baseline (do not run `--replace-workflows`, which could overwrite unrelated customized workflows — or stage and reconcile all workflow diffs per [docs/upgrade-existing-repo.md](../../docs/upgrade-existing-repo.md)), run plain `code-mower upgrade`, reapply the `builder:grok-bot` exclusion while keeping other builders' dispatch rules, and validate with `actionlint` before pushing.

## Files & Upgrade Boundary

- [instructions.md](instructions.md) — Turnkey Grok Bot skill (provenance, preflight, blocked-audit fix rounds, guardrails).
- [bot-trigger.example.json](bot-trigger.example.json) — Declarative triggers for audit wakeups and weekly/release `code-mower self-update`.
- **Upgrades:** Run `code-mower self-update` (PyPI-managed installs) and `code-mower agent setup --builder grok` as separate steps. Repo workflows (`.github/workflows/`) upgrade centrally via `code-mower upgrade` — never per-agent workflow PRs.
