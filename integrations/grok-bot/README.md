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
   Because post-commit `code-mower preflight --lane auto` invokes independent local reviewer CLIs (`claude` and/or `codex`), provision and authenticate those reviewer CLIs in Grok Bot's workspace (or pass `--lane claude` / `--lane codex` if only one is installed locally).
2. **Attach Instructions:** Load [instructions.md](instructions.md) as your Grok Bot prompt/skill; it pairs with each repo's `.code-mower/AGENT_RULES.md`.
3. **Configure Bot Triggers:** Adapt [bot-trigger.example.json](bot-trigger.example.json) to wake on `codex-audit-blocked` / `claude-audit-blocked` for `builder:grok-bot` PRs and run scheduled CLI updates. Note: `local-audit-publication.yml` publishes metadata-only verdicts by default, so remote bots need the trusted default-branch opt-in `publication.include_structured_findings: true` in `code-mower.yml` (see [docs/local-audit-runner.md](../../docs/local-audit-runner.md)) and `Actions: read` permission on private repos to verify publication run/receipt jobs; if disabled, truncated, or unverified, Grok Bot stops and escalates to the maintainer. To prevent duplicate fix-round dispatch when `DISPATCH_TOKEN` is configured (the default `builder_identity.fix_round_mentions.cursor: "@cursor"` also matches `builder:grok-bot` in `.github/workflows/fix-round-dispatch.yml`): (a) if Grok Bot is the sole builder using that entry, remove `cursor` from `builder_identity.fix_round_mentions` and explicitly review and delete the now-obsolete `.github/workflows/fix-round-dispatch.yml` (`code-mower upgrade` leaves obsolete workflows in place); (b) if the repo also uses Cursor (`builder:cursor`), keep Cursor's dispatch rule intact and exclude `builder:grok-bot` only (e.g., narrow the dispatch workflow's label filter to `builder:cursor`, or map `builder:grok-bot` to a separate builder identity without a `fix_round_mentions` entry) while preserving Claude+Codex audit eligibility.

## Files & Upgrade Boundary

- [instructions.md](instructions.md) — Turnkey Grok Bot skill (provenance, preflight, blocked-audit fix rounds, guardrails).
- [bot-trigger.example.json](bot-trigger.example.json) — Declarative triggers for audit wakeups and weekly/release `code-mower self-update`.
- **Upgrades:** Run `code-mower self-update` (PyPI-managed installs) and `code-mower agent setup --builder grok` as separate steps. Repo workflows (`.github/workflows/`) upgrade centrally via `code-mower upgrade` — never per-agent workflow PRs.
