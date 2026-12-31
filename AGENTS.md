# Repository instructions

Read [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, focused checks,
documentation maintenance, privacy rules, and safe GitHub message handling.

## Agent builder provenance and cross-vendor review

- Every agent-authored commit must end with this commit trailer, separated from
  the preceding message by a blank line (substituting your active vendor token:
  `antigravity`, `claude`, `codex`, `cursor`, `devin`, `grok-bot`,
  `grok-build`, or `muse`; `src/code_mower/vendor_families.py` also recognizes
  `hermes`, `gemini`, `gitar`, and `human`):

  ```text
  CODE_MOWER_BUILDER:<vendor>
  ```

- Keep that provenance when amending, rebasing, or squashing commits. Apply the
  matching `builder:<vendor>` PR label so `code-mower/gate` identifies the
  builder reliably.
- Independent cross-vendor peer lanes audit every PR with strict
  author-exclusion (for example, Claude audits Codex PRs; Claude and Codex
  audit Antigravity PRs). Never run a self-audit to satisfy review of your own
  PR, and never remove or mislabel builder provenance to bypass cross-vendor
  review.
- Local preflight is advisory. A passing preflight does not replace the
  revision-bound peer audit or the required `code-mower/gate` check, and does
  not grant merge authority.

## PR size and pre-push checks

- Keep each PR at **600 changed lines or fewer** whenever practical. Split
  independent changes; explain any necessary exception in the PR description.
- Use an isolated git worktree branched from the PR's target base ref
  (default `origin/main`) when running concurrently with other agents so
  unrelated work and other agents' files stay intact.
- Keep each PR single-vendor: do not mix commits from multiple builder vendors
  on the same PR branch, because `code-mower/gate` excludes every contributing
  vendor from merge-authority review (for example, mixing Claude and Codex on
  one PR leaves no eligible merge-authority audit lane in
  `.code-mower/policy.yml`).
- Commit the intended changes (with your `CODE_MOWER_BUILDER:<vendor>` trailer),
  then run local preflight from the repository checkout before every push,
  including fix-round pushes. Always pass `--builder` explicitly matching your
  own active vendor (do not rely on bare `code-mower preflight`, which honors a
  `CODE_MOWER_BUILDER` environment variable ahead of `HEAD`):

  ```bash
  # Run the command matching your own active vendor:
  code-mower preflight --builder antigravity
  code-mower preflight --builder claude
  code-mower preflight --builder codex
  ```

  Its default base is `origin/main`; use `--base <target-ref>` when the PR
  targets another branch. Automatic reviewer selection excludes the supplied
  `--builder` vendor and chooses an independent peer lane. Fix blocking
  findings and rerun against the updated commit. If preflight cannot run,
  report the blocker rather than claiming a pass or substituting a self-audit.
- Also run the focused checks required by [CONTRIBUTING.md](CONTRIBUTING.md)
  (including `scripts/privacy_scan.py`, `ruff`, `unittest`, and `docs_lifecycle`
  when modifying docs).

## Policy and workflows

Repository merge-gate policy lives in `.code-mower/policy.yml` (zero-workflow
Cloud Gate). Validate edits with `code-mower policy validate`, and run
`actionlint` on any modified `.github/workflows/*.yml` file before proposing a
PR. For legacy repositories migrating off copied workflows, follow
[the upgrade guide](docs/upgrade-existing-repo.md).
