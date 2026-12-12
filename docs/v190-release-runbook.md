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
PR_JSON="$(gh pr view "$RELEASE_PR" --repo "$REPO" --json state,mergeCommit)"
python -c \
  'import json, pathlib, sys; from scripts.release_candidate import verify_rehearsal; dist = pathlib.Path(sys.argv[1]); cand = json.loads((dist / "candidate.json").read_text(encoding="utf-8")); pr = json.loads(sys.argv[4]); assert int(cand["release_pr"]) == int(sys.argv[2]) and cand["source_sha"] == sys.argv[3] and pr["state"] == "MERGED" and pr["mergeCommit"]["oid"] == sys.argv[3], (cand, pr); verify_rehearsal(dist, cand)' \
  "$CANDIDATE_DIR" "$RELEASE_PR" "$RELEASE_SHA" "$PR_JSON"
```

`candidate.json` and `rehearsal.json` must bind the release PR, source SHA,
artifact digests, inventories, and every installed-wheel rehearsal. Publication
downloads those retained bytes and does not rebuild them.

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

Resolve the numeric `release.yml` workflow ID once and define a reusable run
verifier for all three `release.yml` runs (no-publish verification, production
PyPI publication, and the `release`-event run):

```bash
PY312="$(command -v python3.12)"
RELEASE_WORKFLOW_ID="$(gh api "repos/$REPO/actions/workflows/release.yml" --jq '.id')"
[[ "$RELEASE_WORKFLOW_ID" =~ ^[0-9]+$ ]]

verify_release_run() {
  local run_id="$1" expected_event="$2" expected_pypi="$3" run_json jobs_json
  gh run watch "$run_id" --repo "$REPO" --exit-status
  run_json="$(gh api "repos/$REPO/actions/runs/$run_id")"
  jobs_json="$(gh api --paginate --slurp "repos/$REPO/actions/runs/$run_id/jobs?per_page=100")"
  env -i PATH="/usr/bin:/bin" "$PY312" -I -c \
    'import json, sys; run = json.loads(sys.argv[1]); pages = json.loads(sys.argv[2]); all_jobs = [j for p in pages for j in p.get("jobs", [])]; assert pages and pages[0].get("total_count") == len(all_jobs), (len(all_jobs), pages[:1]); jobs = {j["name"]: j["conclusion"] for j in all_jobs}; run_id, wf_id, sha, event, pypi = sys.argv[3:8]; assert run["id"] == int(run_id) and run["workflow_id"] == int(wf_id) and run["head_sha"] == sha and run["head_branch"] == "v1.9.0" and run["event"] == event and run["status"] == "completed" and run["conclusion"] == "success" and jobs.get("release-identity") == "success" and jobs.get("build-distributions") == "success" and jobs.get("verify-distributions") == "success" and jobs.get("publish-testpypi") == "skipped" and jobs.get("publish-pypi") == pypi, (run, jobs)' \
    "$run_json" "$jobs_json" "$run_id" "$RELEASE_WORKFLOW_ID" "$RELEASE_SHA" "$expected_event" "$expected_pypi"
}
```

Wait for that exact no-publish verification run (`VERIFY_RUN_ID`) to succeed
with both publish jobs skipped, confirm tag, SHA, candidate identity, digests,
inventories, and rehearsal, and re-verify `resolve-run` uniqueness before
publishing the same candidate:

```bash
VERIFY_RUN_ID=REPLACE_WITH_NO_PUBLISH_VERIFY_RUN_ID
verify_release_run "$VERIFY_RUN_ID" workflow_dispatch skipped
gh workflow run release.yml --repo "$REPO" --ref v1.9.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=true
```

Wait for that exact production publication run (`PUBLISH_RUN_ID`) to succeed
with `publish-pypi == "success"` and `publish-testpypi == "skipped"`, confirm
canonical PyPI serves the exact wheel and sdist SHA-256 digests recorded in
`candidate.json`, confirm `CODE_MOWER_TESTPYPI_PUBLISH` and
`CODE_MOWER_PYPI_PUBLISH` are explicitly `false`, re-verify `$CANDIDATE_DIR`
(`candidate.json` and `rehearsal.json`), confirm the remote `refs/tags/v1.9.0`
commit matches `$RELEASE_SHA`, and verify via paginated `gh api` plus
`scripts/release_candidate.py resolve-run` that a unique attempt-1 candidate
run exists for `$RELEASE_SHA` and matches `$CANDIDATE_RUN_ID` before creating
the GitHub Release:

```bash
PUBLISH_RUN_ID=REPLACE_WITH_PYPI_PUBLISH_RUN_ID
verify_release_run "$PUBLISH_RUN_ID" workflow_dispatch success
TAG_COMMIT_SHA="$(gh api "repos/$REPO/commits/refs/tags/v1.9.0" --jq .sha)"
test "$TAG_COMMIT_SHA" = "$RELEASE_SHA"
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
test "$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)" = "$CANDIDATE_RUN_ID"
```

Create the GitHub Release with the retained wheel and sdist plus immutable
`docs/v190-release-notes.md`. Require the triggered `release`-event run
(`RELEASE_EVENT_RUN_ID`) to derive and verify the same candidate via
`scripts/release_candidate.py resolve-run` and complete with both publication
jobs skipped:

```bash
RELEASE_EVENT_RUN_ID=REPLACE_WITH_RELEASE_EVENT_RUN_ID
verify_release_run "$RELEASE_EVENT_RUN_ID" release skipped
```

Compare downloaded GitHub and canonical PyPI assets byte-for-byte.

## 7. Independent canonical reinstall and closeout

On a clean VM, container, or macOS workstation with no pre-existing system-wide
runner units, download `code-mower==1.9.0` from canonical PyPI without cache or
extra indexes. Verify artifact digests against `candidate.json`, installed
package `RECORD`/metadata integrity, `code-mower --version`, safe init, runner
doctor, Board status, Graphify, and basic Slack. Run every Section 7 upgrade
(`runners upgrade` and `self-update`) inside a scrubbed `env -i` environment
with pip config and caches disabled and canonical PyPI as the sole index
(`PIP_CONFIG_FILE=/dev/null`, `PIP_NO_CACHE_DIR=1`,
`PIP_INDEX_URL=https://pypi.org/simple/`, with no extra index, find-links,
`PIP_PYTHON`, or `PYTHONPATH` set), without mutating any active production
runner, and verify the canonical PyPI wheel digest against `candidate.json`
plus installed package `RECORD`/metadata integrity after each upgrade:

- **Explicit runner-venv upgrade:** seed a disposable runner venv with
  digest-verified `code-mower==1.8.0` (`previous_wheel_sha256` from
  `release.yml`), upgrade it via the reinstalled `1.9.0` CLI
  (`code-mower runners upgrade --venv-path <tmp-venv> --target 1.9.0 --json`)
  confirming `before_version == "1.8.0"` and `after_version == "1.9.0"`, and
  confirm clean `code-mower runners status --venv-path <tmp-venv> --json`
  (`healthy`, `venv_version == "1.9.0"`, `version_drift == false`,
  `issues == []`, `runners == []`).
- **Live automatic runner-venv upgrade via `self-update`:** in a separate
  disposable `HOME` containing a disposable pip-owned virtualenv `1.9.0` CLI
  (so `PIP_CONFIG_FILE=/dev/null` and `PIP_INDEX_URL=https://pypi.org/simple/`
  strictly govern the upgrade rather than `uv`'s system-level config) and a
  second disposable runner venv at `~/.local/share/code-mower/audit-runner-venv`
  seeded with digest-verified `code-mower==1.8.0`, run
  `code-mower self-update --version 1.9.0 --json` (without `--check` or
  `--skip-runner-venv`) under the same canonical-PyPI-only scrubbed pip
  environment; assert that `self-update` automatically discovers and upgrades
  the disposable runner venv from `1.8.0` to `1.9.0` (confirmed via
  `code-mower runners status --json` and by verifying installed package files
  and digests against the retained wheel in `candidate.json`), and confirm a
  subsequent pinned `code-mower self-update --version 1.9.0 --check --json`
  reports `current_version == "1.9.0"`, `target_version == "1.9.0"`, and
  `status == "up_to_date"`.

Record the release SHA, candidate, soak decision, adoption passes, publication
and release-event run IDs, artifact digests, and reinstall evidence on #1241
and the GitHub Release. Close #1241 only after the public package and release
evidence agree.
