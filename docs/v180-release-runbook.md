# v1.8.0 immutable candidate and publication runbook

The release PR performs no tag or package publication. Qualification consumes
the exact retained candidate built from its merge SHA. Index commands select
`code-mower==1.8.0` only after publication.

## 0. Prove the release entry gates

The v1.6.x and v1.7.0 entry gates remain closed: Board clarity #1063,
audit-history hardening #1104, hosted capability tracking #978, and v1.7.0
release #1194 are complete. Recheck the hosted production capability before
candidate dispatch. Require the exact accepted contract identity already
qualified for v1.6.0. A stale response, `accepting: false`, or a changed
schema, version, or digest reopens the gate.

Confirm #1196–#1205, #1209, and #1213–#1217 are ancestors of the prospective
release head.

## 1. Review and merge the release PR

Require one writer, an independent exact-head audit with no P0, P1, or P2
findings, full Python 3.12 through 3.14 CI (triggered automatically on
`release/*`), documentation lifecycle and rendering checks, package projection
and wheel rehearsal, release-integrity checks, and the authoritative gate.
Confirm #1196–#1205, #1209, and #1213–#1217 are ancestors, then bind the merged
PR and SHA:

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

Bind the first successful attempt, download it, and verify it:

```bash
CANDIDATE_RUN_ID=REPLACE_WITH_VERIFIED_RUN_ID
CANDIDATE_DIR="$PWD/v180-candidate-$CANDIDATE_RUN_ID"
gh run download "$CANDIDATE_RUN_ID" --repo "$REPO" \
  --name code-mower-candidate --dir "$CANDIDATE_DIR"
python scripts/release_candidate.py verify --dist "$CANDIDATE_DIR" \
  --source-sha "$RELEASE_SHA" --require-candidate
```

`candidate.json` and `rehearsal.json` must bind the release PR, source SHA,
artifact digests, inventories, and every installed-wheel rehearsal. Publication
downloads those retained bytes and does not rebuild them.

## 3. Qualify the exact candidate

Use disposable environments and the retained wheel for:

- a fresh install without uv or pipx using Python 3.12;
- an upgrade from v1.7.0 with state preservation and disposable rollback;
- the checkout-free remote observer and safe init paths;
- PR-side `CODE_MOWER_BUILDER:<vendor>` commit-trailer author exclusion (#1209)
  and single-command `code-mower upgrade` with baseline matching and
  fail-closed structural preservation (#1213);
- canonical `.code-mower/AGENT_RULES.md` generation and thin reusable
  `workflow_call` gate (`.github/workflows/code-mower-gate-reusable.yml`,
  #1215);
- live `--delta-context` stateful delta re-auditing, convergence telemetry, and
  path-aware `solo`/`team`/`regulated` policy profiles (#1196, #1198, #1199,
  #1216);
- pre-baked read-only execution-capable audit sandbox (`execution_sandbox.py`,
  #1217);
- zero-setup local retroactive PR replay (`code-mower replay --last N`, #1214)
  and offline cross-vendor calibration benchmark (#1203);
- durable SQLite operator store, fenced idempotency ledger, observe-only
  `ShadowOperator`, pinned ACP registry cache/drift detection, and advisory
  PR-size `doctor` guardrails (#1197, #1200–#1202, #1205);
- Board, Graphify, GitHub App gate, basic Slack lifecycle, metadata-only
  privacy, and capability-gated lifecycle-summary regression checks; and
- two independent installation or upgrade passes in clean environments.

## 4. Run one bounded private Slack telemetry canary

Revalidate the accepted v1.6.0 bounded private Slack telemetry canary and local
versus hosted reconciliation. Because v1.8.0 does not expand the Slack,
privacy, cloud, or hosted service-contract boundaries, do not create paid
provider work unless comparison with v1.7.0 finds an unexpected provider,
privacy, cloud, or service-contract change. If new provider work becomes
necessary, obtain a numeric task and aggregate campaign ACU cap first, and
record provider exit, authorized usage, and settled usage as separate facts.
Record only public identifiers and sanitized outcomes.

## 5. Soak and independent adoption

Keep candidate bytes unchanged for at least 24 hours after the final source
change. During the interval, obtain the two independent installation or upgrade
passes required above. A source or packaged-document change restarts
qualification. If a shortened soak is requested, record the reason, risk,
independent evidence, and rollback plan on #1218 before publication.

## 6. Owner decision, unchanged tag, and publication

After qualification, recheck the release PR, independent review, CI,
authoritative gate, candidate digests, adoption passes, and current PyPI state.

### Tag and publish unchanged bytes

Tag the release merge SHA and run no-publish verification first:

```bash
git fetch origin "$RELEASE_SHA"
test "$(gh pr view "$RELEASE_PR" --repo "$REPO" --json mergeCommit --jq '.mergeCommit.oid')" = "$RELEASE_SHA"
git tag -a v1.8.0 "$RELEASE_SHA" -m 'Code Mower v1.8.0'
git push origin refs/tags/v1.8.0
test "$(git rev-list -n 1 v1.8.0)" = "$RELEASE_SHA"
gh workflow run release.yml --repo "$REPO" --ref v1.8.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=false
```

Verify the tag, SHA, candidate identity, digests, inventories, and rehearsal.
Then publish the same candidate:

```bash
gh workflow run release.yml --repo "$REPO" --ref v1.8.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=true
```

Keep release-event publish variables (`CODE_MOWER_TESTPYPI_PUBLISH` and
`CODE_MOWER_PYPI_PUBLISH`) explicitly `false`. Before creating the GitHub
Release, confirm the remote `refs/tags/v1.8.0` commit matches `$RELEASE_SHA`
and verify via paginated `gh api` plus
`scripts/release_candidate.py resolve-run` that a unique attempt-1 candidate
run exists for `$RELEASE_SHA` and matches `$CANDIDATE_RUN_ID`:

```bash
TAG_COMMIT_SHA="$(gh api "repos/$REPO/commits/refs/tags/v1.8.0" --jq .sha)"
test "$TAG_COMMIT_SHA" = "$RELEASE_SHA"
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
test "$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)" = "$CANDIDATE_RUN_ID"
```

Create the GitHub Release with the retained wheel and sdist plus immutable
release notes. Require the release-event run to derive and verify the same
candidate via `scripts/release_candidate.py resolve-run` and skip both
publication jobs. Compare downloaded GitHub and canonical PyPI assets
byte-for-byte.

## 7. Independent canonical reinstall and closeout

Download `code-mower==1.8.0` from canonical PyPI without cache or extra
indexes. Verify artifact digests, `code-mower --version`, installed metadata,
safe init, runner doctor, Board status, Graphify, and basic Slack. Record the
release SHA, candidate, soak decision, adoption passes, publication and
release-event run IDs, artifact digests, and reinstall evidence on #1218 and
the GitHub Release. Close #1218 only after the public package and release
evidence agree.
