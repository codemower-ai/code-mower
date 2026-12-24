---
name: verify
description: Fast, deterministic pre-push verification checklist for codemower-ai/code-mower.
---

# Verify (`codemower-ai/code-mower`)

Run these checks before every commit/push. Fix every failure at the root cause.

## 1. Fast Gate
```bash
ruff check src tests scripts
python3 scripts/privacy_scan.py
PYTHONPATH=src python3 -m unittest tests/test_ci_and_doc_contracts.py tests/test_docs_lifecycle.py
```
Plus focused `PYTHONPATH=src python3 -m unittest <relevant test modules>` for every changed area.

## 2. Real End-to-End Proof
- **CLI / Gate / Audit changes:** `code-mower smoke` (must pass `red -> fixed -> green`) and `code-mower policy validate`.
- **Docs or release-metadata changes:**
  ```bash
  PYTHONPATH=src python3 -m code_mower.docs_lifecycle
  PYTHONPATH=src python3 scripts/render_release.py --check
  ```
- **Workflow changes:** `actionlint .github/workflows/*.yml`.
- **Always before push (after committing with `CODE_MOWER_BUILDER:<vendor>`):**
  ```bash
  code-mower preflight --builder <vendor>  # pass --base <target-ref> for non-default base branches
  ```

## 3. Anti-Shortcuts
- Never claim a test or preflight passed without running it on the exact `HEAD` commit.
- Never silence a finding with `# noqa`, skipped tests, or one-liner code-golf to dodge the 600-LOC budget.
- Never self-audit your own PR or strip/alter `CODE_MOWER_BUILDER:<vendor>`.

## 4. Edge-Case Pass
Check touched code against [docs/SECURITY.md](../../../docs/SECURITY.md):
- Fail closed on invalid/missing inputs, symlinks, non-default branches, and unverified webhooks.
- Keep PRs `<= 600` changed lines (`<= 450` target on Round 1) and `<= 15` files.
