# Repository instructions

Read [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, focused checks,
documentation maintenance, privacy rules, and safe GitHub message handling.

## Codex builder provenance and review

- Every commit authored by Codex must end with this commit trailer, separated
  from the preceding message by a blank line:

  ```text
  CODE_MOWER_BUILDER:codex
  ```

- Keep that provenance when amending or squashing Codex-authored commits. Use
  the `builder:codex` PR label so the gate can identify the builder reliably.
- Claude audits Codex-built changes. Never use a Codex self-audit to satisfy
  review of a Codex-built PR, and never remove or mislabel builder provenance
  to bypass cross-vendor review.
- The local preflight is advisory. A passing preflight does not replace the
  revision-bound peer audit or the required `code-mower/gate` check, and does
  not grant merge authority.

## PR size and pre-push checks

- Keep each PR at **600 changed lines or fewer** whenever practical. Split
  independent changes; explain any necessary exception in the PR description.
- Commit the intended changes, then run this command from the repository
  checkout before every push, including fix-round pushes:

  ```bash
  code-mower preflight --builder codex
  ```

  Its default base is `origin/main`; use `--base <target-ref>` when the PR
  targets another branch. With builder `codex`, automatic reviewer selection
  chooses Claude and excludes Codex. Fix blocking findings and rerun against
  the updated commit. If preflight cannot run, report the blocker rather than
  claiming a pass or substituting a self-audit.
- Also run the focused checks required by `CONTRIBUTING.md` for the changed
  files. Keep unrelated work and other agents' working files intact.

## Generated setup

Follow [the upgrade guide](docs/upgrade-existing-repo.md) when refreshing
workflows. Stage generated output separately, review differences, and retain
repository-specific support paths, enabled builders, and token boundaries.
Run actionlint on regenerated workflows before proposing a PR.
