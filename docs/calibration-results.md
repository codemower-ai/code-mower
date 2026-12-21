# Cross-Vendor Calibration Benchmark & Local Day-1 Replay

Code Mower provides two zero-setup verification workflows so teams can validate
independent cross-vendor review before wiring GitHub workflows, secrets, or a
GitHub App:

1. **Zero-setup Day-1 local replay** (`code-mower replay --last 5`) — strictly
   read-only analysis of recent commits in any local git checkout. `--dry-run`
   is offline with zero code egress; live replay sends commit diffs to the
   configured vendor CLIs (`claude`, `codex`).
2. **Calibration benchmark CLI** (`code-mower calibration bench`, backed by
   `src/code_mower/calibration_benchmark.py` and `calibration_suite.py`) —
   deterministic scoring of recall, clean-control false-positive rate (FPR),
   Wilson 95% confidence intervals, cross-vendor orthogonality, and model /
   harness version-bump gating. `--list` and `--results-file` are 100% offline
   (zero code egress); `--live` sends only the synthetic seeded diffs to the
   selected local reviewer CLIs.

## Day-1 Zero-Setup Local Replay

Preview commit scope, diff budgets, and reviewer lanes offline (zero egress),
then run live replay across your configured local reviewer CLIs:

```bash
code-mower replay --last 5 --dry-run
code-mower replay --last 5 --lanes claude,codex --json
```

Safety guarantees: strictly read-only (runs reviewer CLIs inside an isolated
temporary directory without mutating the repository or `.git/worktrees`),
`--last` capped at `25`, oversized diffs (`> --max-diff-bytes`, default
`120000`) marked `skipped_oversized`, and per-commit errors isolated cleanly.
Live replay transmits commit diffs to the selected vendor CLIs' model providers.

## Calibration Benchmark CLI (`code-mower calibration bench`)

Inspect the seeded suite offline, run live vendor CLIs, persist baselines with
model/harness provenance, and gate reviewer upgrades on recall/FPR or version
bumps:

```bash
# List the 51 seeded cases offline (zero egress):
code-mower calibration bench --list

# Run live reviewer CLIs and save a provenance-pinned baseline scorecard
# (pin Codex with --model codex=<model> or CODE_MOWER_CODEX_MODEL / CODEX_MODEL / OPENAI_MODEL,
# since the codex provider template has no default_model and --gate/--check-version-bump require model provenance):
code-mower calibration bench --live --lanes claude,codex --model codex=<codex-model> \
  --save-baseline .code-mower/calibration-baseline.json

# Gate a run (or offline --results-file) against a saved baseline (exits non-zero on regression/drift):
code-mower calibration bench --live --lanes claude,codex --model codex=<codex-model> \
  --baseline .code-mower/calibration-baseline.json --gate --markdown

# Check whether installed model or harness CLI versions drifted from the saved baseline (exits non-zero on bump):
code-mower calibration bench --baseline .code-mower/calibration-baseline.json \
  --model codex=<codex-model> --check-version-bump
# Combine with --live to automatically re-benchmark and re-gate only when a version bump is detected:
code-mower calibration bench --baseline .code-mower/calibration-baseline.json \
  --model codex=<codex-model> --check-version-bump --live --json
```

Additional supported flags include `--results-file`, `--cases-file`,
`--model <lane=model>`, `--harness-version`, `--repo-label`,
`--line-tolerance`, `--timeout`, `--json`, and `--markdown`.

## Calibration Methodology (`code_mower.calibrationBenchmark.v1`)

- **Corpus (`default_seeded_benchmark_cases()`, suite `seeded-v1`):** 51
  synthetic sanitized cases covering 36 defective diffs across 21 defect classes
  (`auth_bypass`, `bundle_leak`, `command_injection`, `crypto_weakness`,
  `data_loss`, `deadlock`, `dos_backtracking`, `fail_open_auth`,
  `fail_open_validation`, `path_traversal`, `race_condition`,
  `rate_limit_starvation`, `readonly_container`, `resource_leak`, `secret_leak`,
  `snapshot_race`, `sql_injection`, `ssrf`, `state_corruption`,
  `symlink_escape`, `webhook_forgery`) plus 15 clean controls (0 defects; target
  clean-control FPR `<5%`).
- **Matching**: exact max-cardinality min-cost bipartite matching within
  `line_tolerance=5`; duplicates, `line=0`, and `[redacted-path]` never inflate recall.
- **Statistics**: `wilson_95_interval(tp, total_defects)` for 95% CIs (`None`
  on zero denominator) and pairwise orthogonality (`both_caught`, `only_vendor_a`,
  `only_vendor_b`, `combined_recall`, `unique_catch_rate`, `jaccard_agreement`).

## Synthetic Reference Baseline

Deterministic offline output on the original 8-case synthetic subset (each vendor catches 4/6
defects with 2 shared, 2 unique catches each, and 0 clean-control false positives):

| Reviewer / Pair | Recall | Wilson 95% CI | Precision | Clean-Control FPR | Orthogonality / Combined |
| --- | --- | --- | --- | --- | --- |
| `claude` (synthetic) | `66.7%` (4/6) | `[0.300, 0.903]` | `100.0%` | `0.0%` (0/2) | 2 unique (`33.3%` of union) |
| `codex` (synthetic) | `66.7%` (4/6) | `[0.300, 0.903]` | `100.0%` | `0.0%` (0/2) | 2 unique (`33.3%` of union) |
| `claude` + `codex` | — | — | — | `0.0%` | Combined `100.0%` (6/6), Jaccard `0.333` |

## Reproduce Locally For Any Reviewer Pair

```bash
python3 -c "
from code_mower.calibration_benchmark import (
    VendorRunInput, default_seeded_benchmark_cases, evaluate_calibration_benchmark,
)
cases = default_seeded_benchmark_cases()[:8]
d = [c.defects[0] for c in cases[:6]]
def mk(v, hits):
    return [VendorRunInput(v, c.case_id, 'BLOCKED' if i in hits else 'PASS',
            [{'file': d[i].file_path, 'line': d[i].line_start + hits[i], 'severity': d[i].expected_severity, 'title': f'{v} finding {i}'}] if i in hits else ())
            for i, c in enumerate(cases)]
runs = mk('claude', {0: 2, 1: 0, 3: 3, 5: 1}) + mk('codex', {0: 4, 2: 2, 3: 4, 4: 4})
print(evaluate_calibration_benchmark(cases, runs, line_tolerance=5).to_json())
"
```
