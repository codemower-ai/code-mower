# Code Mower Public Release Checklist

v4.2.1 uses the exact install pin `code-mower==4.2.1`. Verify the command path
and version after installing. Use the [v4.2.1 qualification contract](v421-qualification.md)
for required observations and the [candidate runbook](v421-release-runbook.md)
for prepublication local-wheel rehearsals and publication. Sanitized observed
results belong on the release tracking issue and the GitHub Release. Index commands select the release
after publication; offline preparation does not establish live Slack readiness.


Use this checklist for public OSS readiness and release qualification. The standalone
`code-mower` repository is public; the remaining work is to make the first
install, first doctor run, first audit, and first report boring for users who do
not know the original reference repos.

## Current Public Status

- Public repository exists.
- Apache-2.0 `LICENSE` and `NOTICE` are present.
- The package has public releases and reports its version with
  `code-mower --version`.
- The v4.2.1 source defines package-index entrypoint `code-mower==4.2.1`
  (GitHub tag `v4.2.1`). Confirm that the tag and package version are published
  before using the index command. Its first-run setup diagnostic is
  `code-mower doctor --adoption --repo OWNER/REPO`, and
  `code-mower lanes status --repo OWNER/REPO`
  as the operator snapshot. `v1.4.2` superseded `v1.4.1` when release
  [#952](https://github.com/codemower-ai/code-mower/issues/952) closed;
  `doctor --preflight` and `doctor --v05` remain compatibility presets for
  scripts.
- The v4.2.1 supervised-pilot source includes Python 3.12+ install hardening,
  hosted-builder doctor postures, non-expiring token diagnostics, native
  redacted lane status, local Board, Board history, spend/verdict timelines,
  owner queue, optional metadata-only agent cards, Board doctor, Board reset,
  supervised controller dry-run policy, promoted/manual pilot readiness,
  provider-diversity fixtures, the universal orchestrator prompt pack, Board
  multi-instance handling, setup drift reporting, explicit package-index
  rehearsal opt-ins, the public Board demo rehearsal, local release
  qualification, resumable provider campaigns, Board campaign visibility, and
  opt-in metadata-only `adoption_run` cloud reporting. v1.4.2 adds the
  work-first Board views, provider-neutral remote lifecycle observations, exact
  local work observations, repository-aware `board stop --repo`, and the
  macOS-only persistent Board service (the legacy local Board CLI is now
  retired in favor of `code-mower mcp serve` Observe MCP and
  <https://codemower.com/app>); v1.4.1's
  optional local Graphify repository-graph provider remains available and
  outside the base dependency set.
- The README now shows a shortened `doctor --adoption --repo OWNER/REPO`
  example so fresh users can see the payoff before installing.
- The first-run transcript, architecture overview, cloud data contract, and
  changelog exist as public trust/readiness artifacts.
- Top-level CLI help is first-user focused: `code-mower --help` shows the
  launch-safe commands, while `code-mower --help-all` exposes provider,
  migration, labeler, and operator commands.
- `docs/first-user-install-rehearsal.md` records the executable release-gate
  path: package install, easy-mode smoke, first value report, cloud upload dry
  run, and dogfood dry run. Re-run it against the public tag before widening
  beyond supervised pilots. Alpha-specific rehearsal notes live under
  `docs/archive/` as historical transcripts.
- Public CI now runs the package-install first-user rehearsal from the current
  checkout, and release-gate rehearsals run against the published PyPI release
  before widening.
- CodeMower.com rows now need stable evidence/detail URLs and JSON exports
  before dashboard changes are treated as release-ready. A chart that cannot be
  traced back to token-safe upload/event metadata is not trustworthy enough for
  early adopters.
- Private reference/product repos have proven pinned standalone consumption and
  mirror removal while preserving their own CI/deploy gates.
- Hosted/commercial service implementation remains outside the public OSS repo.

## Release Requirements

- `README.md` is public-safe, product-oriented, and does not require access to
  private product/reference repositories.
- README and first-run docs show concrete output, not only positioning and
  abstract architecture.
- Public docs explain repo strategy, commercial boundary, GitHub setup, provider
  setup, cloud export privacy, cloud data contract, architecture,
  privacy/threat model, code-structure direction, and easy-mode first run.
- README answers why Code Mower exists beyond manually running a single AI
  reviewer: lane consistency, setup diagnostics, calibration, spend/latency, and
  evidence-gated promotion.
- Standalone CI passes from a clean clone.
- `code-mower init --preset team` and
  `code-mower doctor --adoption --repo OWNER/REPO` work in a fresh toy repo.
- `code-mower --help` makes the first-user path obvious without exposing all
  advanced/operator commands by default.
- `code-mower doctor --adoption --repo OWNER/REPO` runs provider-declared smoke
  probes and optional cloud-token diagnostics without leaking raw auth/provider
  output or token values into shareable JSON.
- `scripts/smoke_easy_mode.py --json` passes in a fresh virtual environment.
- `scripts/fresh_clone_rehearsal.py --json` passes against the release commit.
- `code-mower migration package-install-rehearsal --package-spec . --json`
  passes in CI and produces a passing `first_user_readiness` scorecard; published
  package specs add `--allow-package-index`.
- Secret scans are clean.
- Privacy scans are clean: no personal paths, private repo slugs, raw auth
  output, or likely secrets.
- Live calibration artifacts from proprietary products are either omitted,
  anonymized, or intentionally published by the repository owner.
- Generated package manifest contains no private repo paths or private product
  assumptions.
- Provider matrix identifies which lanes are local, hosted, manual, optional,
  informational, or merge-gating eligible.
- Cloud export/upload docs state that upload is opt-in, dry-run-first, and
  inspectable.
- Issue templates, contributing guide, security policy, and support boundaries
  are ready enough for early OSS users.
- The old personal source repo either points clearly to
  `https://github.com/codemower-ai/code-mower` or is archived.
- The public repo has branch protection, required CI, secret scanning,
  Dependabot, security policy, issue templates, pull request template,
  Discussions, and at least two owner/admin-capable maintainers.
- Public-source and package-index install paths are documented separately from
  private-fork/deploy-key install paths.
- At least one fresh public toy repo and one private GitHub repo complete the
  easy-mode flow without reference-repo assumptions.
- At least one cold install rehearsal and one existing-repo upgrade rehearsal
  are recorded on the release PR or epic, including the installed version,
  first-user readiness, setup-drift posture, and any filed follow-up issues.
- A normal release candidate soaks for at least 24 hours after its final source
  change and completes at least two independent cold-install or upgrade passes
  during that window. An emergency patch may shorten the soak only when its
  release issue records the reason, risk, independent evidence, and rollback
  plan.
- The orchestrator prompt pack has one common install/upgrade prompt that
  works across Claude Code, Codex, Cursor/Grok Bot, Antigravity, Devin, Muse,
  and future providers without requiring repo-specific private context.
- Source-checkout and release-rehearsal commands use `scripts/dev-python` or
  `.venv/bin/python`; docs and gates do not rely on ambient `python`/`python3`
  resolving to a safe interpreter or on raw source-path environment imports.
- Ruff linting runs in CI with a deliberately small `E`/`F`/`W`/`B` rule set
  before broader formatting/type-checking decisions.
- Core behavior has direct tests for verdict parsing, calibration/value-report
  math, cloud bundle privacy, and at least one provider-runner stub path.
- CodeMower.com has a published retention policy and user-visible deletion or
  export path before broad cloud-data invitations.
- A current post-release effectiveness assessment exists and distinguishes
  operational dogfood evidence from calibrated lane-promotion evidence.

## Release Gate

Before tagging a public release, run these from a clean standalone checkout:

First finalize the README opening release statement and the matching CHANGELOG
entry, release notes, qualification contract and publication instructions in
the reviewed final release preparation PR. Verify ancestry from the previous
published tag through every merge listed in the release source inventory. For
example, published `v2.2.0` (`4820e59f`, PR `#1418`) verified ancestry from
`v2.1.0` (`#1402`, `e7a92096`) through `#1419` (`a08c0206`), covering all 12
merges in its [source inventory](v220-qualification.md#source-inventory).
Retain #1063/#1109, #1104/#1107 and #1119/#1120 as ancestors.
Recheck the completed hosted entry evidence before
building: PR #542 at `bcddaa25c633f2dcf8fa2077d6ecb8004c1d8f88`, GitHub
deployment `6581697672`, Ready production deployment
`dpl_HxhK4CHrYPkCCzjxS9rGjSuBG8C8`, and the exact accepting capability and
tenant-isolated acceptance probe recorded in #978 comment `5770184083`. A
changed schema, version, digest, or accepting state reopens the gate. Follow the
[immutable release text gate](pypi-release.md):
run `python src/code_mower/release_identity.py --tag vX.Y.Z` with the actual
proposed tag before creating it. Publication progress belongs in the release
issue, not in temporary promises inside the immutable public text. Independent
review, CI, and the authoritative Code Mower gate must pass on that exact final
docs head before merge; release and publication still require the owner decision.

```bash
scripts/dev-python -m venv .venv
.venv/bin/python -m pip install -e ".[test]"
.venv/bin/code-mower --version
.venv/bin/python -m ruff check .
.venv/bin/python scripts/smoke_easy_mode.py --code-mower-bin .venv/bin/code-mower --json
.venv/bin/code-mower doctor --adoption --json
.venv/bin/python scripts/fresh_clone_rehearsal.py --repo-url "$(pwd)" --ref HEAD --python .venv/bin/python --json
.venv/bin/code-mower migration package-install-rehearsal --package-spec . --python .venv/bin/python --json
```

Keep running this from a fresh clone before tagging. Do not publish unless the
generated package passes the same path outside the developer's long-lived
worktree.

The 24-hour soak starts again after any source or packaged-document change that
requires a new candidate. Rerunning the same rehearsal on the same host does
not count as two independent adoption passes.

`scripts/dev-python` is the checked-in source checkout interpreter resolver. It
refuses Python older than 3.12, including stale virtualenvs and old system
`python3` shims, so release work cannot accidentally use a broken local
interpreter.

## Ongoing Hardening Candidates

- Publish a short "easy mode" walkthrough using a toy repo.
- Keep the newest GitHub release marked Latest so GitHub's latest-release
  endpoint resolves for early adopters.
- Confirm the release workflow builds source and wheel distributions for every
  public release.
- Keep PyPI trusted publishing, GitHub release artifacts, and the GitHub Latest
  marker aligned for every release.
- Run [docs/pypi-release.md](pypi-release.md) against the intended package
  index before changing the canonical pinned install command.
- Run `code-mower migration release-readiness --json` before any TestPyPI or
  production PyPI promotion. It should pass with zero failed checks for package
  version consistency, release workflow gates, trusted publishing docs, and
  package-index rehearsal commands.
- Keep calibration auto-discovery in the release gate. The package-install
  rehearsal should generate a draft corpus from offline PR metadata and
  round-trip it through `calibration value-report`; before widening, also run
  `code-mower calibration auto-discover --repo OWNER/REPO --last-n 20` in at
  least one public toy/real repository.
- Add a short terminal recording, screenshot, or transcript of the first
  `doctor --adoption --repo OWNER/REPO` run to the README/website.
- Expand [docs/troubleshooting.md](troubleshooting.md) as new setup traps are
  found in early-adopter installs.
- Add a migration note for teams that want to start with informational-only
  lanes.
- Add a short explanation of how local benchmark reports can later be shared with
  the hosted service.
- Decompose the largest extraction-era modules where it materially
  improves contributor onboarding: calibration, doctor, cloud, package, and
  provider runners.
- Extract a shared provider-audit runner so provider-specific wrappers contain
  provider behavior rather than repeated PR checkout, subprocess, verdict,
  comment-posting, and cleanup orchestration.
- Remove shipped-package `tools` import fallbacks and direct-source
  compatibility shims from console entrypoints after the PyPI install path is
  the documented happy path. Unsupported direct execution should fail with a
  precise install/remediation message.
- Keep the package root small enough to explain in one pass. Large root modules
  should either become subpackages or have an explicit architecture note.
- Add focused unit tests around the large modules instead of relying mostly on
  release-hygiene integration tests.
- Add static-analysis gates in stages: broaden Ruff for stable subpackages
  first, then add scoped type checking as module contracts stabilize.
- Add a zero-config first-value experiment — a future "try this repository"
  entry point, not a command that exists today —
  that can auto-discover recent PR history, generate a draft corpus, and
  produce a value report without asking a new user to understand the full
  calibration model first.
- Make the public repository the clear source of truth for OSS users. Private
  product repos should consume pinned public releases, not appear to generate or
  overwrite the public package.
- Split CLI docs into first-user commands and operator/internal commands so
  `--help` does not bury the early-adopter path under bridge/labeler verbs.

## Ongoing Public-Repo Duties

- Keep the GitHub Latest release, PyPI package, README pin, and release notes in
  sync.
- Sync CodeMower.com public release facts, setup/docs copy, and feature highlights
  at every point release (`vX.Y.Z`) and confirm `code-mower doctor --fleet`
  passes with zero `web_metadata` drift and healthy post-release telemetry.
- Keep commercial backend code and commercialization plans in a private repo.
- Keep product repos private unless there is a separate product reason to make
  them public.
- Keep private reference-repo names out of public docs unless they are necessary
  examples and the repo owner has intentionally made them public.
- Re-run the public fresh-clone/install rehearsal before every release.

## Product Safety Rule

Public release work should happen primarily in the standalone Code Mower repo.
Product repos should only receive pinned wrapper/config updates after standalone
changes prove clean.
