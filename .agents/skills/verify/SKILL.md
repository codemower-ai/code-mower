---
name: verify
description: Fast, deterministic pre-push verification checklist for codemower-ai/code-mower.
---

# Verify (`codemower-ai/code-mower`)

Run these checks before every commit/push. Fix every failure at the root cause.

## 1. Fast Gate
Run with the repository virtual environment (`.venv/bin/python`, per `CONTRIBUTING.md`):
```bash
.venv/bin/ruff check src tests scripts
.venv/bin/python scripts/privacy_scan.py
PYTHONPATH=src .venv/bin/python -m unittest tests/test_ci_and_doc_contracts.py tests/test_docs_lifecycle.py
```
Plus focused `PYTHONPATH=src .venv/bin/python -m unittest <relevant test modules>` for every changed area.

## 2. Real End-to-End Proof
- **CLI / Policy / Gate / Audit changes:** `PYTHONPATH=src .venv/bin/python -m code_mower.cli smoke` (`red -> fixed -> green`) and `PYTHONPATH=src .venv/bin/python -m code_mower.cli policy validate` (also required for policy-only changes).
- **Docs or release-metadata changes:**
  ```bash
  PYTHONPATH=src .venv/bin/python -m code_mower.docs_lifecycle
  PYTHONPATH=src .venv/bin/python -m code_mower.migration release-readiness --json
  PYTHONPATH=src .venv/bin/python scripts/render_release.py --check
  PYTHONPATH=src .venv/bin/python -m unittest tests/test_documentation.py tests/test_documented_commands.py tests/test_release_contract.py tests/test_release_hygiene.py tests/test_release_identity.py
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
