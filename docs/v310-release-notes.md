# Code Mower v3.1.0 Release Notes

Code Mower v3.1.0 delivers rolling PR comment mirrors for sanitized blocked findings, durable control-plane worker drain endpoints, v2-first CLI and `doctor` simplification, opt-in `blocking.docs_only_severities`, zero-drift CI/doc CLI parser contracts, and graduated security/P2 hardening. These 11 merges (#1467) build on v3.0.0 (#1464, `5595e4834bc645610baf453c5bd006cb0f15c9c5`).

## What changed

- **Cloud Gate PR findings mirror & worker drain (#1468, #1476):** Mirrors sanitized blocked audit findings into a single rolling bot-authored PR comment (`<!-- CODE_MOWER_BLOCKED_FINDINGS:<lane> -->`) whenever `publication.include_structured_findings: true`, auto-updating to `RESOLVED` on `PASS` (#1476); adds durable `POST /worker/drain`, `POST /worker/resume`, zero-TOCTOU atomic claim drain checks, and `GET /worker/status` in-flight drain telemetry (#1468).
- **v2-first CLI, `doctor`, and docs-only policy (#1469, #1470):** Promotes `app` and `worker` into top-level `code-mower --help`, enables native `.code-mower/policy.yml` support in `doctor` and `controller`, suppresses legacy v0.5–v1.x `doctor` flags while preserving compatibility, and cleans up stale `init --easy` hints (#1470); adds opt-in `blocking.docs_only_severities` enforced via fail-closed `git diff --raw -z` across `worker`, `codex`, `claude`, `antigravity`, and `preflight` (#1469).
- **Zero-drift contracts, docs audit & hardening (#1465, #1466, #1471, #1475, #1479, #1480, #1481):** Adds CI test-module and canonical doc CLI parser contract tests (#1475), fixes `ci.yml`'s docs-only fast path and reconciles 13 active docs (#1466), resolves graduated P2 items in `app_create`, `doctor_fleet`, and `render_release` (#1471, closing #1446 and #1461), enables repo Cloud Gate squash auto-merge (#1465), and hardens size-guardrail override labels (#1480), context-pack symlink refusal (#1479), and `local_llm` contents API path percent-encoding (#1481).

## Upgrade

```bash
code-mower self-update --version 3.1.0 && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 3.1.0`. See [upgrade guide](upgrade-existing-repo.md), [qualification](v310-qualification.md), and [runbook](v310-release-runbook.md). Rollback v3.0.0: wheel `458846d9bc75a4a5b3a21f4d477c24e384c3fec349a32bec15e698c62b901a90`, sdist `aa8ef6e7b8286c0e16ab0804fa5d1460e50b948bddb8232cb3a56f0290be3ac2`.
