# v4.2.0 immutable candidate and publication runbook

The release PR performs no tag or package publication. Qualification consumes the exact retained candidate built from its merge SHA; index commands select `code-mower==4.2.0` only after publication.

## 0. Prove the release entry gates

Recheck #1063, #1104 and #978; require the exact accepted contract identity and stop on schema, version, or digest drift. Verify v4.1.1 (#1683) and all 18 merges in [source inventory](v420-qualification.md#source-inventory). Run in a full checkout of the proposed release head:

```bash
set -euo pipefail
BASE=281ae0a08c54e54d8e60eee3f4ae9071cdc027c4
TIP=b160752c522ada873ac2e5cf2fcddf11851d3628
git merge-base --is-ancestor "$BASE" "$TIP"
git merge-base --is-ancestor "$TIP" HEAD
test "$(git rev-list --count "$BASE..$TIP")" = 18
```

## 1. Review and merge the release PR

Require one writer and an independent exact-head audit with zero P0–P2 findings, green Python 3.12–3.14 CI, docs lifecycle/rendering, wheel rehearsal, release integrity, and the authoritative gate. Bind the merged PR, verify its merge SHA is a descendant of `$TIP`, and record it:

```bash
set -euo pipefail
REPO=codemower-ai/code-mower
RELEASE_PR=REPLACE_WITH_RELEASE_PR
BASE=281ae0a08c54e54d8e60eee3f4ae9071cdc027c4
TIP=b160752c522ada873ac2e5cf2fcddf11851d3628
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
WORKTREE_DIR="$TMP_ROOT/v420-release"
git fetch origin "$RELEASE_SHA"
git worktree add --detach "$WORKTREE_DIR" "$RELEASE_SHA"
cd "$WORKTREE_DIR"
scripts/dev-python -m venv .venv
.venv/bin/python -m pip install 'PyYAML>=6.0' 'packaging>=23.2'
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
CANDIDATE_RUN_ID="$(printf '%s\n' "$CANDIDATE_RUNS_JSON" | .venv/bin/python scripts/release_candidate.py resolve-run --runs - --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)"
[[ "$CANDIDATE_RUN_ID" =~ ^[0-9]+$ ]]
CANDIDATE_DIR="$PWD/v420-candidate-$CANDIDATE_RUN_ID"
gh run download "$CANDIDATE_RUN_ID" --repo "$REPO" --name code-mower-candidate --dir "$CANDIDATE_DIR"
.venv/bin/python scripts/release_candidate.py verify --dist "$CANDIDATE_DIR" --source-sha "$RELEASE_SHA" --require-candidate
.venv/bin/python -c "from pathlib import Path; import sys; from scripts.release_candidate import verify, verify_rehearsal; d=Path(sys.argv[1]); m=verify(d, sys.argv[3], candidate=True); m['release_pr']==int(sys.argv[2]) or sys.exit('PR mismatch'); verify_rehearsal(d, m)" "$CANDIDATE_DIR" "$RELEASE_PR" "$RELEASE_SHA"
```

## 3. Qualify the exact candidate

In a clean Python 3.12 env (`PYTHONPATH` unset, offline wheelhouse), verify a fresh install without uv or pipx, `code-mower 4.2.0`, `site-packages` imports, extras absent, remote observer, safe init previews, `--help-all`, and offline `code-mower smoke`. Rehearse an upgrade from v4.1.1 and disposable rollback against baseline wheel `909035e965d573e5a2ddb23094c5b7e09256078472d269caf81a18ebe28d0af6` and sdist `1816f33c13aefb07eb4b5865738b17cadf2a683a3617ae051ddfa64621de6484`. Run the live multi-clone Observe MCP pilot (`~/.config/code-mower/fleet.json` clones, git worktrees, and open PRs exercising `mower_check_overlap` across `planned`, `working_tree`, `branch`, and `auto` modes, plus incomplete-coverage, conflicting-provenance, stale-`HEAD`, zero-paid-call, zero-mutation, and offline-fallback checks) and verify T3 Code stdio interoperability with Codex and Claude sessions via global and per-project configs against `code-mower mcp serve` (see [MCP Server ADR](adr-mcp-server.md)). Run the pre-publication checks in the [evidence matrix](v420-qualification.md#required-observations) (including `tests/lineage_consumer_fixtures.py` with preflight tests) covering #1684, #1685, #1686, #1687, #1688, #1689, #1690, #1691, #1692, #1693, #1694, #1696, #1700, #1701, #1702, #1704, #1706, #1707.

## 4. Run one bounded private Slack telemetry canary

Recheck Board, Graphify, basic Slack lifecycle, and the metadata-only, capability-gated lifecycle-summary contract. Keep private records local. If paid work is needed, authorize numeric per-task and aggregate campaign ACU limits first and record provider exit, authorized usage, and settled usage separately.

## 5. Soak and independent adoption

Soak unchanged artifacts for 24 hours with two independent installation or upgrade passes (only an owner-approved emergency patch may shorten the soak, after recording reason, risk, independent evidence, and rollback plan on the release PR before publication).

## 6. Owner decision, unchanged tag, and publication

Record owner approval, tag `$RELEASE_SHA`, and run no-publish first:

```bash
set -euo pipefail
.venv/bin/python src/code_mower/release_identity.py --tag v4.2.0
git tag -a v4.2.0 "$RELEASE_SHA" -m 'Code Mower v4.2.0'
git push origin refs/tags/v4.2.0
test "$(git rev-list -n 1 v4.2.0)" = "$RELEASE_SHA"
test "$(git ls-remote origin 'refs/tags/v4.2.0^{}' | cut -f1)" = "$RELEASE_SHA"
gh workflow run release.yml --repo "$REPO" --ref v4.2.0 -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" -f publish_testpypi=false -f publish_pypi=false
```

Wait for that no-publish run to succeed with both publish jobs skipped and matching `code-mower-dist` digests, then dispatch production PyPI publication:

```bash
gh workflow run release.yml --repo "$REPO" --ref v4.2.0 -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" -f publish_testpypi=false -f publish_pypi=true
```

Require the production run to succeed with only `publish-pypi` publishing, verify canonical PyPI digests, re-run the Section 2 paginated `gh api --paginate --slurp ... | .venv/bin/python scripts/release_candidate.py resolve-run --runs - --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only` check to confirm it still uniquely resolves to `$CANDIDATE_RUN_ID`, and set/confirm `CODE_MOWER_TESTPYPI_PUBLISH` and `CODE_MOWER_PYPI_PUBLISH` are `false` before creating the GitHub Release attaching the retained wheel and sdist with `docs/v420-release-notes.md`. Confirm the resulting `release`-event workflow run succeeds, resolves the same `$CANDIDATE_RUN_ID`, and skips both publish jobs before closeout.

## 7. Independent canonical reinstall, fleet rollout, and closeout

Download `code-mower==4.2.0` from canonical PyPI (caches disabled), compare wheel and sdist byte-for-byte with retained and GitHub assets, verify `code-mower 4.2.0` + offline smoke, deploy Railway Cloud Gate, roll out the worker host, local CLI, and fleet repos, run lockstep `codemower.com` `release-facts` sync and `npm run release:parity` verification, verify post-rollout `code-mower doctor --fleet` (without `--skip-smoke`) reports `0` failures with passing (non-skipped) worker smoke checks across all configured lanes, and record run IDs and digests on the release PR and the GitHub Release.
