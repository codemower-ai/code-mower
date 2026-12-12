# v1.9.0 immutable candidate and publication runbook

The release PR performs no tag or package publication. Qualification consumes
the exact retained candidate built from its merge SHA. Index commands select
`code-mower==1.9.0` only after publication.

## 0. Prove the release entry gates

The v1.6.x, v1.7.0, and v1.8.0 entry gates remain closed: Board clarity #1063,
audit-history hardening #1104, hosted capability tracking #978, v1.7.0 release
#1194, and v1.8.0 release #1218 are complete. Recheck the hosted production
capability before candidate dispatch. Require the exact accepted contract identity
already qualified for v1.6.0. A stale response, `accepting: false`, or a changed
schema, version, or digest reopens the gate.

Confirm #1221, #1222, #1226, #1227, #1233, #1234, and #1240 are ancestors of
the prospective release head.

## 1. Review and merge the release PR

Require one writer, an independent exact-head audit with no P0, P1, or P2
findings, full Python 3.12 through 3.14 CI (triggered automatically on
`release/*`), documentation lifecycle and rendering checks, package projection
and wheel rehearsal, release-integrity checks, and the authoritative gate.
Confirm #1221, #1222, #1226, #1227, #1233, #1234, and #1240 are ancestors, then
bind the merged PR and SHA:

```bash
set -euo pipefail
REPO=codemower-ai/code-mower
RELEASE_PR=REPLACE_WITH_RELEASE_PR
test "$(gh pr view "$RELEASE_PR" --repo "$REPO" --json state --jq '.state')" = MERGED
RELEASE_SHA="$(gh pr view "$RELEASE_PR" --repo "$REPO" --json mergeCommit --jq '.mergeCommit.oid')"
[[ "$RELEASE_SHA" =~ ^[0-9a-f]{40}$ ]]
```

## 2. Build and retain the merge-SHA candidate once

Dispatch while `main` still equals the release SHA. The workflow rejects a
branch mismatch and any rerun:

```bash
gh workflow run release-candidate.yml --repo "$REPO" --ref main \
  -f expected_sha="$RELEASE_SHA" -f release_pr="$RELEASE_PR"
```

Create a clean detached worktree at `$RELEASE_SHA` so local release tooling
matches `v1.9.0`, resolve the unique attempt-1 candidate run via paginated
`gh api` plus `scripts/release_candidate.py resolve-run`, download the retained
candidate, and verify both `candidate.json` and `rehearsal.json` (per
[PyPI Release Runbook](pypi-release.md)):

```bash
WORKTREE_DIR="$(mktemp -d)/v190-release"
git fetch origin "$RELEASE_SHA"
git worktree add --detach "$WORKTREE_DIR" "$RELEASE_SHA"
cd "$WORKTREE_DIR"
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
CANDIDATE_RUN_ID="$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)"
[[ "$CANDIDATE_RUN_ID" =~ ^[0-9]+$ ]]
CANDIDATE_DIR="$PWD/v190-candidate-$CANDIDATE_RUN_ID"
gh run download "$CANDIDATE_RUN_ID" --repo "$REPO" \
  --name code-mower-candidate --dir "$CANDIDATE_DIR"
python scripts/release_candidate.py verify --dist "$CANDIDATE_DIR" \
  --source-sha "$RELEASE_SHA" --require-candidate
```

Also verify `rehearsal.json` with `scripts.release_candidate.verify_rehearsal`
(per [PyPI Release Runbook](pypi-release.md)). `candidate.json` and
`rehearsal.json` must bind the release PR, source SHA, artifact digests,
inventories, and every installed-wheel rehearsal. Publication downloads those
retained bytes and does not rebuild them.

## 3. Qualify the exact candidate

Use disposable environments and the retained wheel for:

- a fresh install without uv or pipx using Python 3.12;
- an upgrade from v1.8.0 with state preservation and disposable rollback;
- the checkout-free remote observer and safe init paths;
- offline installed-wheel verification of `code-mower self-update`
  (`self_update.py`, #1221, #1240) and `code-mower runners status / upgrade /
  add` (`runners.py`, #1240) in a clean temporary Python 3.12 venv under an
  isolated environment: verify the retained wheel's SHA-256 against
  `candidate.json`, install the retained wheel offline from pre-staged local
  dependency wheels, confirm `code-mower --version` and `site-packages` import
  containment outside the checkout, and run exact-`$RELEASE_SHA`
  `tests/test_self_update.py` and `tests/test_runners.py` (reserving live PyPI
  `self-update` and `runners upgrade` checks for post-publication Section 7,
  since pre-publication PyPI still serves `1.8.0`);
- `code-mower agent setup` / `agent status` (`agent_setup.py`, #1222) and
  `preflight` builder auto-detect plus single-pass exhaustive findings (#1233);
- opted-in sanitized private-repo findings with temp-worktree path
  normalization (#1226) and `code-mower audit-findings` (`audit_findings.py`,
  #1227);
- `clear_stale` author-exclusion enforcement and blank-line `Co-Authored-By:`
  trailer resilience (#1233);
- GitHub-App-aware `doctor --adoption` (`app_id=15368` deadlock detection,
  `--fix-branch-protection`, owner-in-`*_BOT_AUTHORS` guard, and unrequired
  `DISPATCH_TOKEN` suppression, #1234);
- Board, Graphify, GitHub App gate, basic Slack lifecycle, metadata-only
  privacy, and capability-gated lifecycle-summary regression checks; and
- two independent installation or upgrade passes in clean environments.

## 4. Run one bounded private Slack telemetry canary

Revalidate the accepted v1.6.0 bounded private Slack telemetry canary and local
versus hosted reconciliation. Because v1.9.0 does not expand the Slack,
privacy, cloud, or hosted service-contract boundaries, do not create paid
provider work unless comparison with v1.8.0 finds an unexpected provider,
privacy, cloud, or service-contract change. If new provider work becomes
necessary, obtain a numeric task and aggregate campaign ACU cap first, and
record provider exit, authorized usage, and settled usage as separate facts.
Record only public identifiers and sanitized outcomes.

## 5. Soak and independent adoption

Keep candidate bytes unchanged for at least 24 hours after the final source
change. During the interval, obtain the two independent installation or upgrade
passes required above. A source or packaged-document change restarts
qualification. If a shortened soak is requested, record the reason, risk,
independent evidence, and rollback plan on #1241 before publication.

## 6. Owner decision, unchanged tag, and publication

Before creating tag `v1.9.0`, complete all pre-tag gates on #1241: recheck the
release PR, independent review, CI, authoritative gate, candidate digests,
`rehearsal.json` verification, soak decision, adoption passes, and current PyPI
state; complete independent cross-vendor exact-candidate audits bound to
`$RELEASE_SHA` and `$CANDIDATE_RUN_ID`; re-verify release identity
(`python src/code_mower/release_identity.py --tag v1.9.0`) and unique
`resolve-run` candidate identity on `$RELEASE_SHA`; and record explicit
repository-owner approval on #1241 authorizing tagging and PyPI publication.

### Tag and publish unchanged bytes

Tag the release merge SHA and run no-publish verification first:

```bash
git fetch origin "$RELEASE_SHA"
test "$(gh pr view "$RELEASE_PR" --repo "$REPO" --json mergeCommit --jq '.mergeCommit.oid')" = "$RELEASE_SHA"
python src/code_mower/release_identity.py --tag v1.9.0
git tag -a v1.9.0 "$RELEASE_SHA" -m 'Code Mower v1.9.0'
git push origin refs/tags/v1.9.0
test "$(git rev-list -n 1 v1.9.0)" = "$RELEASE_SHA"
gh workflow run release.yml --repo "$REPO" --ref v1.9.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=false
```

Wait for that exact `release.yml` no-publish verification run to complete with
`conclusion == "success"` and both publication jobs skipped (using the workflow
run verifier in [PyPI Release Runbook](pypi-release.md)), confirm tag, SHA,
candidate identity, digests, inventories, and rehearsal, and re-verify
`resolve-run` uniqueness before publishing the same candidate:

```bash
gh workflow run release.yml --repo "$REPO" --ref v1.9.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=true
```

Wait for that exact `release.yml` production publication run to complete with
`publish-pypi` succeeding and `publish-testpypi` skipped (per
[PyPI Release Runbook](pypi-release.md)), and confirm canonical PyPI serves the
exact wheel and sdist SHA-256 digests recorded in `candidate.json`. Keep
release-event publish variables (`CODE_MOWER_TESTPYPI_PUBLISH` and
`CODE_MOWER_PYPI_PUBLISH`) explicitly `false`. Before creating the GitHub
Release, re-verify `$CANDIDATE_DIR` (`candidate.json` and `rehearsal.json`),
confirm the remote `refs/tags/v1.9.0` commit matches `$RELEASE_SHA`, and verify
via paginated `gh api` plus `scripts/release_candidate.py resolve-run` that a
unique attempt-1 candidate run exists for `$RELEASE_SHA` and matches
`$CANDIDATE_RUN_ID`:

```bash
TAG_COMMIT_SHA="$(gh api "repos/$REPO/commits/refs/tags/v1.9.0" --jq .sha)"
test "$TAG_COMMIT_SHA" = "$RELEASE_SHA"
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
test "$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)" = "$CANDIDATE_RUN_ID"
```

Create the GitHub Release with the retained wheel and sdist plus immutable
`docs/v190-release-notes.md`. Require the triggered `release`-event run to
derive and verify the same candidate via
`scripts/release_candidate.py resolve-run` and complete with both publication
jobs skipped (verified per [PyPI Release Runbook](pypi-release.md)). Compare
downloaded GitHub and canonical PyPI assets byte-for-byte.

## 7. Independent canonical reinstall and closeout

On a clean VM, container, or macOS workstation with no pre-existing system-wide
runner units, download `code-mower==1.9.0` from canonical PyPI without cache or
extra indexes. Verify artifact digests, `code-mower --version`, installed
metadata, safe init, runner doctor, Board status, Graphify, and basic Slack. In
an isolated environment without mutating any active production runner, seed a
disposable runner venv with digest-verified `code-mower==1.8.0`
(`previous_wheel_sha256` from `release.yml`), upgrade it via the reinstalled
`1.9.0` CLI (`code-mower runners upgrade --venv-path <tmp-venv> --target 1.9.0 --json`)
confirming `before_version == "1.8.0"` and `after_version == "1.9.0"`, confirm
clean `code-mower runners status --venv-path <tmp-venv> --json` (`healthy`,
`venv_version == "1.9.0"`, `version_drift == false`, `issues == []`,
`runners == []`), and confirm pinned
`code-mower self-update --version 1.9.0 --check --skip-runner-venv --json`
reports `current_version == "1.9.0"`, `target_version == "1.9.0"`, and
`status == "up_to_date"`. Record the release SHA, candidate, soak decision,
adoption passes, publication and release-event run IDs, artifact digests, and
reinstall evidence on #1241 and the GitHub Release. Close #1241 only after the
public package and release evidence agree.
