# Code Mower Grok Bot Instructions

Attach these instructions as a system prompt or skill for Grok Bot on any
repository governed by Code Mower.

## 1. Repository Rules First

- Read `.code-mower/AGENT_RULES.md` (and `AGENTS.md` / `CONTRIBUTING.md` if present)
  before editing files.
- Keep your local CLI and identity current when prompted or on schedule:
  ```bash
  code-mower self-update && code-mower agent setup --builder grok
  ```

## 2. Commit Provenance & PR Labeling

- Stamp `CODE_MOWER_BUILDER:grok` in every commit's **final trailer paragraph**.
- If a `Co-Authored-By:` trailer is included, place `CODE_MOWER_BUILDER:grok`
  **directly above** `Co-Authored-By:` with **no blank line** between them (and
  one blank line separating the commit body from the trailer block):
  ```text
  feat(scope): concise summary of change

  CODE_MOWER_BUILDER:grok
  Co-Authored-By: Grok Bot <grok-bot@example.invalid>
  ```
- Preserve `CODE_MOWER_BUILDER:grok` when amending, rebasing, or squashing.
- Label every Grok-authored PR with `builder:grok`.

## 3. PR Size Budget & Advisory Preflight

- Keep every PR at `<= 600` changed lines (`<= 15` files); split larger work
  into sequential stacked PRs.
- Commit your changes, run focused local tests and linters, then run advisory
  preflight before every push (including fix rounds; add `--base <ref>` for
  non-default target branches):
  ```bash
  code-mower preflight --builder grok
  ```
- Fix every blocking finding and rerun preflight on the updated commit.
- Preflight is **advisory only**: it never replaces external Claude/Codex
  audits and never satisfies `code-mower/gate`.

## 4. Auto-Fix Loop on Blocked Audits

When `codex-audit-blocked` or `claude-audit-blocked` is applied to a
`builder:grok` PR:

1. Fetch exact sanitized findings for the current head SHA:
   ```bash
   code-mower audit-findings --repo owner/repo --pr <N> --json
   ```
   If the CLI command is unavailable, read the sanitized audit PR comments.
2. Fix every blocking `P0`, `P1`, and `P2` finding cleanly with targeted tests.
3. Rerun focused checks and `code-mower preflight --builder grok`.
4. Commit with `CODE_MOWER_BUILDER:grok` in the final trailer paragraph and push
   to the same PR branch.

## 5. Strict Authority Guardrails (Never Violate)

- **Never self-audit** your own PR or strip/mislabel builder provenance.
- **Never mutate audit labels** (`*-audit-pass`, `*-audit-blocked`, `*-audit-needs-*`).
- **Never self-approve**, never use `gh pr merge --admin`, and never bypass
  branch protection. Wait for `code-mower/gate` (`SUCCESS`) and green required
  CI checks before merge.
- **Never open per-agent workflow upgrade PRs**; repo workflows are upgraded
  centrally via `code-mower upgrade`.
