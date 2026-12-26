# Code Mower v3.3.1 Release Notes

Code Mower v3.3.1 fixes remote macOS SSH `antigravity` worker smoke probes by running them inside an isolated, ephemeral `gui/<uid>` LaunchAgent with fail-closed `launchctl bootout`, replaces remaining obsolete v1/v2 `init` and `doctor` CLI hints in `next_steps.py` and `migration.py`, aligns `README.md` and active fleet/CLI docs with `v3.3.x`, and enables `docs_only_severities: [P0, P1]`, `effort: auto`, and `p2_round_limit: 4` in `.code-mower/policy.yml`. These 6 merges (#1569) build on v3.3.0 (#1545, `17ec70cf7b33e886bf41657ccf50ea279beba54e`).

## What changed

- **macOS `gui/<uid>` Antigravity remote smoke probe (#1564):** Executes macOS SSH `antigravity` worker smoke probes inside an ephemeral, isolated `gui/<uid>` LaunchAgent (`0600` allowlisted env JSON, bounded output reads, and fail-closed `launchctl bootout`) when an active `gui/<uid>` session is available on the worker host, enabling remote `code-mower doctor --fleet` smoke checks for configured `antigravity` workers alongside `codex` and `claude` without `--skip-smoke`.
- **CLI hint & regression fixes (#1566):** Replaces removed `init --easy`, `init --profile`, `doctor --easy`, and `--set-transport` hints in `src/code_mower/next_steps.py` and `src/code_mower/migration.py` with valid v3 commands and extends `tests/test_cli_v310_surface.py` to prevent regressions.
- **Active-doc accuracy & repository policy tuning (#1563, #1565, #1567, #1570):** Aligns `README.md` (`12` core CLI commands) and active fleet/onboarding docs with `--worker-host`, `900s` Antigravity preflight defaults, and `v3.3.x` (#1563, #1565); removes obsolete v1/v2 `init` flags and `v2.3.0` pins across 10 active docs (#1567); enables `docs_only_severities: [P0, P1]`, `effort: auto`, and `p2_round_limit: 4` in `.code-mower/policy.yml` (#1570).

## Upgrade

```bash
code-mower self-update --version 3.3.1 --refresh && hash -r && code-mower --version && code-mower agent sync-rules
```

Expect `code-mower 3.3.1`. See [upgrade guide](https://github.com/codemower-ai/code-mower/blob/v3.3.1/docs/upgrade-existing-repo.md), [qualification](https://github.com/codemower-ai/code-mower/blob/v3.3.1/docs/v331-qualification.md), and [runbook](https://github.com/codemower-ai/code-mower/blob/v3.3.1/docs/v331-release-runbook.md). Rollback v3.3.0: wheel `954d002b593e19d230594ed7b9da2cd0a947f199c36c22302546a588e49b08d4`, sdist `629752016e82148dc9f32ecb5d2d8028408e11c62f65e6a1b5d3833d9a57ac06`.
