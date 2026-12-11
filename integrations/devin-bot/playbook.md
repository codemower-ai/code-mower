# Code Mower Devin Playbook

Copy this playbook into Devin for any repository governed by Code Mower.

## 1. Repository Rules First

- Read `.code-mower/AGENT_RULES.md` (and `AGENTS.md` / `CONTRIBUTING.md` if present)
  before editing files.
- Keep your local CLI and identity current when prompted or on schedule:
  ```bash
  code-mower self-update && code-mower agent setup --builder devin
  ```

## 2. Commit Provenance & PR Labeling

- Stamp `CODE_MOWER_BUILDER:devin` in every commit's **final trailer paragraph**.
- If Devin adds `Co-Authored-By:`, place `CODE_MOWER_BUILDER:devin` **directly
  above** `Co-Authored-By:` with **no blank line** between them (and one blank
  line separating the commit body from the trailer block):
  ```text
  feat(scope): concise summary of change

  CODE_MOWER_BUILDER:devin
  Co-Authored-By: Devin <devin-ai-integration[bot]@users.noreply.github.com>
  ```
- Preserve `CODE_MOWER_BUILDER:devin` when amending, rebasing, or squashing.
- Label every Devin-authored PR with `builder:devin`.

## 3. PR Size Budget & Advisory Preflight

- Keep every PR at `<= 600` changed lines (`<= 15` files); split larger work
  into sequential stacked PRs.
- Commit your changes, run focused local tests and linters, then run advisory
  preflight before every push (including fix rounds; add `--base <ref>` for
  non-default target branches):
  ```bash
  code-mower preflight --builder devin
  ```
- Fix every blocking finding and rerun preflight on the updated commit.
- Preflight is **advisory only**: it never replaces external Claude/Codex
  audits and never satisfies `code-mower/gate`.

## 4. Auto-Fix Loop on Blocked Audits

When `codex-audit-blocked` or `claude-audit-blocked` is applied to a
`builder:devin` PR:

1. Fetch exact sanitized findings for the current head SHA:
   ```bash
   code-mower audit-findings --repo owner/repo --pr <N> --json
   ```
   If the CLI command is unavailable, read the sanitized audit PR comments.
2. Fix every blocking `P0`, `P1`, and `P2` finding cleanly with targeted tests.
3. Rerun focused checks and `code-mower preflight --builder devin`.
4. Commit with `CODE_MOWER_BUILDER:devin` directly above `Co-Authored-By:` and
   push to the same PR branch.

## 5. Strict Authority Guardrails (Never Violate)

- **Never self-audit** your own PR or strip/mislabel builder provenance.
- **Never mutate audit labels** (`*-audit-pass`, `*-audit-blocked`, `*-audit-needs-*`).
- **Never self-approve**, never use `gh pr merge --admin`, and never bypass
  branch protection. Wait for `code-mower/gate` (`SUCCESS`) and green required
  CI checks before merge.
- **Never open per-agent workflow upgrade PRs**; repo workflows are upgraded
  centrally via `code-mower upgrade`.
