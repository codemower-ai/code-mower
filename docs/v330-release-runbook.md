# v3.3.0 immutable candidate and publication runbook

The release PR for #1545 performs no tag or package publication. Qualification consumes the exact retained candidate built from its merge SHA; index commands select `code-mower==3.3.0` only after publication.

## 0. Prove the release entry gates

Recheck #1063, #1104 and #978; require the exact accepted contract identity and stop on schema, version, or digest drift. Verify v3.2.0 (#1542) and all 14 merges in [source inventory](v330-qualification.md#source-inventory). Run in a full checkout of the proposed release head:

```bash
set -euo pipefail
BASE=f77f6d238403bdc4280876374a78d6acee8c8a84
TIP=ce2309b766bb13655853e1a8f285d56fcb79cd3f
git merge-base --is-ancestor "$BASE" "$TIP"
git merge-base --is-ancestor "$TIP" HEAD
test "$(git rev-list --count "$BASE..$TIP")" = 14
```

## 1. Review and merge the release PR

Require one writer and an independent exact-head audit with zero P0–P2 findings, green Python 3.12–3.14 CI, docs lifecycle/rendering, wheel rehearsal, release integrity, and the authoritative gate. Bind the merged PR, verify its merge SHA is a descendant of `$TIP`, and record it:

```bash
set -euo pipefail
REPO=codemower-ai/code-mower
RELEASE_PR=REPLACE_WITH_RELEASE_PR
BASE=f77f6d238403bdc4280876374a78d6acee8c8a84
TIP=ce2309b766bb13655853e1a8f285d56fcb79cd3f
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
WORKTREE_DIR="$TMP_ROOT/v330-release"
git fetch origin "$RELEASE_SHA"
git worktree add --detach "$WORKTREE_DIR" "$RELEASE_SHA"
cd "$WORKTREE_DIR"
scripts/dev-python -m venv .venv
.venv/bin/python -m pip install 'PyYAML>=6.0' 'packaging>=23.2'
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
CANDIDATE_RUN_ID="$(printf '%s\n' "$CANDIDATE_RUNS_JSON" | .venv/bin/python scripts/release_candidate.py resolve-run --runs - --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)"
[[ "$CANDIDATE_RUN_ID" =~ ^[0-9]+$ ]]
CANDIDATE_DIR="$PWD/v330-candidate-$CANDIDATE_RUN_ID"
gh run download "$CANDIDATE_RUN_ID" --repo "$REPO" --name code-mower-candidate --dir "$CANDIDATE_DIR"
.venv/bin/python scripts/release_candidate.py verify --dist "$CANDIDATE_DIR" --source-sha "$RELEASE_SHA" --require-candidate
.venv/bin/python -c "from pathlib import Path; import sys; from scripts.release_candidate import verify, verify_rehearsal; d=Path(sys.argv[1]); m=verify(d, sys.argv[3], candidate=True); m['release_pr']==int(sys.argv[2]) or sys.exit('PR mismatch'); verify_rehearsal(d, m)" "$CANDIDATE_DIR" "$RELEASE_PR" "$RELEASE_SHA"
```

## 3. Qualify the exact candidate

In a clean Python 3.12 env (`PYTHONPATH` unset, offline wheelhouse), verify a fresh install without uv or pipx, `code-mower 3.3.0`, `site-packages` imports, extras absent, remote observer, safe init previews, `--help-all`, and offline `code-mower smoke`. Rehearse an upgrade from v3.2.0 and disposable rollback against baseline wheel `770f0855e7a88bc5fb615b122143675f671ff6a77c3530d43c571114273f38c6` and sdist `f81139b55ffc8ffc309cb3739f42a37cc6c4e971e05837b22130af8660ab2b66`. Run the [evidence matrix](v330-qualification.md#required-observations) (including `tests/lineage_consumer_fixtures.py` with preflight tests) covering #1543, #1544, #1546, #1547, #1548, #1549, #1550, #1551, #1553, #1554, #1555, #1556, #1560, #1561.

## 4. Run one bounded private Slack telemetry canary

Recheck Board, Graphify, basic Slack lifecycle, and the metadata-only, capability-gated lifecycle-summary contract. Keep private records local. If paid work is needed, authorize numeric per-task and aggregate campaign ACU limits first and record provider exit, authorized usage, and settled usage separately.

## 5. Soak and independent adoption

Soak unchanged artifacts for 24 hours with two independent installation or upgrade passes (only an owner-approved emergency patch may shorten the soak, after recording reason, risk, independent evidence, and rollback plan on #1545 before publication).

## 6. Owner decision, unchanged tag, and publication

Record owner approval on #1545, tag `$RELEASE_SHA`, and run no-publish first:

```bash
set -euo pipefail
.venv/bin/python src/code_mower/release_identity.py --tag v3.3.0
git tag -a v3.3.0 "$RELEASE_SHA" -m 'Code Mower v3.3.0'
git push origin refs/tags/v3.3.0
test "$(git rev-list -n 1 v3.3.0)" = "$RELEASE_SHA"
test "$(git ls-remote origin 'refs/tags/v3.3.0^{}' | cut -f1)" = "$RELEASE_SHA"
gh workflow run release.yml --repo "$REPO" --ref v3.3.0 -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" -f publish_testpypi=false -f publish_pypi=false
```

Wait for that no-publish run to succeed with both publish jobs skipped and matching `code-mower-dist` digests, then dispatch production PyPI publication:

```bash
gh workflow run release.yml --repo "$REPO" --ref v3.3.0 -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" -f publish_testpypi=false -f publish_pypi=true
```

Require the production run to succeed with only `publish-pypi` publishing, verify canonical PyPI digests, and set/confirm `CODE_MOWER_TESTPYPI_PUBLISH` and `CODE_MOWER_PYPI_PUBLISH` are `false` before creating the GitHub Release attaching the retained wheel and sdist with `docs/v330-release-notes.md`. Confirm the resulting `release`-event workflow run succeeds, resolves the same `$CANDIDATE_RUN_ID`, and skips both publish jobs before closeout.

## 7. Independent canonical reinstall and closeout

Download `code-mower==3.3.0` from canonical PyPI (caches disabled), compare wheel and sdist byte-for-byte with retained and GitHub assets, verify `code-mower 3.3.0` + offline smoke, and record run IDs and digests on #1545 and the GitHub Release.
