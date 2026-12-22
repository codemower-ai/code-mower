# v3.0.0 immutable candidate and publication runbook

The release PR for #1441 performs no tag or package publication. Qualification consumes the exact retained candidate built from its merge SHA; index commands select `code-mower==3.0.0` only after publication.

## 0. Prove the release entry gates

Recheck #1063, #1104 and #978; require the exact accepted contract identity and stop on schema, version, or digest drift. Verify v2.3.0 (#1438) and all 20 merges in [source inventory](v300-qualification.md#source-inventory). Run in a full checkout of the proposed release head:

```bash
set -euo pipefail
BASE=aea8b50ba927c4b745de4bbc84c778c7231fae54
TIP=49bc852f1f64b5526cc14d7ad81f02225e52abf0
git merge-base --is-ancestor "$BASE" "$TIP"
git merge-base --is-ancestor "$TIP" HEAD
test "$(git rev-list --count "$BASE..$TIP")" = 20
```

## 1. Review and merge the release PR

Require one writer and an independent exact-head audit with zero P0–P2 findings, green Python 3.12–3.14 CI, docs lifecycle/rendering, wheel rehearsal, release integrity, and the authoritative gate. Bind the merged PR, verify its merge SHA is a descendant of `$TIP`, and record it:

```bash
set -euo pipefail
REPO=codemower-ai/code-mower
RELEASE_PR=REPLACE_WITH_RELEASE_PR
BASE=aea8b50ba927c4b745de4bbc84c778c7231fae54
TIP=49bc852f1f64b5526cc14d7ad81f02225e52abf0
test "$(gh pr view "$RELEASE_PR" --repo "$REPO" --json state --jq '.state')" = MERGED
RELEASE_SHA="$(gh pr view "$RELEASE_PR" --repo "$REPO" --json mergeCommit --jq '.mergeCommit.oid')"
[[ "$RELEASE_SHA" =~ ^[0-9a-f]{40}$ ]]
git fetch origin "$RELEASE_SHA"
git merge-base --is-ancestor "$BASE" "$TIP"
git merge-base --is-ancestor "$TIP" "$RELEASE_SHA"
```

## 2. Build and retain the merge-SHA candidate once

Dispatch while `main` equals `$RELEASE_SHA` (rejects branch mismatch/reruns):

```bash
gh workflow run release-candidate.yml --repo "$REPO" --ref main -f expected_sha="$RELEASE_SHA" -f release_pr="$RELEASE_PR"
```

Wait for attempt-1 `status == "completed"` and `conclusion == "success"`, then resolve via `scripts/release_candidate.py resolve-run` and verify `candidate.json` and `rehearsal.json` (publication downloads retained bytes and does not rebuild):

```bash
set -euo pipefail
[[ "$RELEASE_SHA" =~ ^[0-9a-f]{40}$ ]]
TMP_ROOT="$(mktemp -d)"
test -d "$TMP_ROOT"
WORKTREE_DIR="$TMP_ROOT/v300-release"
git fetch origin "$RELEASE_SHA"
git worktree add --detach "$WORKTREE_DIR" "$RELEASE_SHA"
cd "$WORKTREE_DIR"
scripts/dev-python -m venv .venv
.venv/bin/python -m pip install 'PyYAML>=6.0' 'packaging>=23.2'
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
CANDIDATE_RUN_ID="$(printf '%s\n' "$CANDIDATE_RUNS_JSON" | .venv/bin/python scripts/release_candidate.py resolve-run --runs - --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)"
[[ "$CANDIDATE_RUN_ID" =~ ^[0-9]+$ ]]
CANDIDATE_DIR="$PWD/v300-candidate-$CANDIDATE_RUN_ID"
gh run download "$CANDIDATE_RUN_ID" --repo "$REPO" --name code-mower-candidate --dir "$CANDIDATE_DIR"
.venv/bin/python scripts/release_candidate.py verify --dist "$CANDIDATE_DIR" --source-sha "$RELEASE_SHA" --require-candidate
.venv/bin/python -c "from pathlib import Path; import sys; from scripts.release_candidate import verify, verify_rehearsal; d=Path(sys.argv[1]); m=verify(d, sys.argv[3], candidate=True); m['release_pr']==int(sys.argv[2]) or sys.exit('PR mismatch'); verify_rehearsal(d, m)" "$CANDIDATE_DIR" "$RELEASE_PR" "$RELEASE_SHA"
```

## 3. Qualify the exact candidate

In a clean Python 3.12 env (`PYTHONPATH` unset, offline wheelhouse), verify a fresh install without uv or pipx, `code-mower 3.0.0`, `site-packages` imports, extras absent, remote observer, safe init previews, `--help-all`, and offline `code-mower smoke`. Rehearse an upgrade from v2.3.0 and disposable rollback against baseline wheel `c52e63fa58fc7bf2b110cf3131022cbfb1f95bd4b05b3d1903a3228bbdd9b468` and sdist `51eb412847e0477c9e70f05362d40042c01cb180951bd80ec05a9c2c047a6d32`. Run the [evidence matrix](v300-qualification.md#required-observations) (including `tests/lineage_consumer_fixtures.py` with preflight tests) covering #1439, #1440, #1442, #1444, #1445, #1447, #1448, #1449, #1450, #1451, #1452, #1453, #1454, #1455, #1456, #1457, #1459, #1460, #1462, #1463.

## 4. Run one bounded private Slack telemetry canary

Recheck Board, Graphify, basic Slack lifecycle, and the metadata-only, capability-gated lifecycle-summary contract. Keep private records local. If paid work is needed, authorize numeric per-task and aggregate campaign ACU limits first and record provider exit, authorized usage, and settled usage separately.

## 5. Soak and independent adoption

Soak unchanged artifacts for 24 hours with two independent installation or upgrade passes (or record reason, risk, evidence, and rollback plan on #1441 before an owner-approved shorter soak).

## 6. Owner decision, unchanged tag, and publication

Record owner approval on #1441, tag `$RELEASE_SHA`, and run no-publish first:

```bash
set -euo pipefail
.venv/bin/python src/code_mower/release_identity.py --tag v3.0.0
git tag -a v3.0.0 "$RELEASE_SHA" -m 'Code Mower v3.0.0'
git push origin refs/tags/v3.0.0
test "$(git rev-list -n 1 v3.0.0)" = "$RELEASE_SHA"
test "$(git ls-remote origin 'refs/tags/v3.0.0^{}' | cut -f1)" = "$RELEASE_SHA"
gh workflow run release.yml --repo "$REPO" --ref v3.0.0 -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" -f publish_testpypi=false -f publish_pypi=false
```

Wait for that no-publish run to succeed with both publish jobs skipped and matching `code-mower-dist` digests, then dispatch production PyPI publication:

```bash
gh workflow run release.yml --repo "$REPO" --ref v3.0.0 -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" -f publish_testpypi=false -f publish_pypi=true
```

Require the production run to succeed with only `publish-pypi` publishing, verify canonical PyPI digests, and set/confirm `CODE_MOWER_TESTPYPI_PUBLISH` and `CODE_MOWER_PYPI_PUBLISH` are `false` before creating the GitHub Release attaching the retained wheel and sdist with `docs/v300-release-notes.md`. Confirm the resulting `release`-event workflow run succeeds, resolves the same `$CANDIDATE_RUN_ID`, and skips both publish jobs before closeout.

## 7. Independent canonical reinstall and closeout

Download `code-mower==3.0.0` from canonical PyPI (caches disabled), compare wheel and sdist byte-for-byte with retained and GitHub assets, verify `code-mower 3.0.0` + offline smoke, and record run IDs and digests on #1441 and the GitHub Release.
