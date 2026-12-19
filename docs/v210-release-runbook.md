# v2.1.0 immutable candidate and publication runbook

The release PR for #1384 performs no tag or package publication. Qualification
consumes the exact retained candidate built from its merge SHA. Index commands
select `code-mower==2.1.0` only after publication.

## 0. Prove the release entry gates

Recheck Board clarity #1063, audit-history hardening #1104 and hosted
capability #978. Require the exact accepted contract identity and a fresh
accepting response. Stop on a schema, version or digest change.

Verify the v2.0.0 baseline (#1382) and each of the 15 merges through #1401
in the [source inventory](v210-qualification.md#source-inventory). Run in a
full checkout of the proposed release head.

```bash
set -euo pipefail
BASE=aaafa18344219938850a539f5698a415b860a22c
TIP=97f41a099a8385b947eff63bff15b0753a499616
git merge-base --is-ancestor "$BASE" "$TIP"
git merge-base --is-ancestor "$TIP" HEAD
test "$(git rev-list --count "$BASE..$TIP")" = 15
git log --reverse --format="%H %s" "$BASE..$TIP"
```

## 1. Review and merge the release PR

Require one writer and an independent exact-head audit with no P0, P1 or P2
findings. Check Python 3.12 through 3.14 CI, docs lifecycle and rendering,
package inventory, wheel rehearsal, release integrity and the authoritative gate.
The `antigravity/v210-release-prep` PR runs Python 3.12 by default. Verify the
full matrix separately. Document the atomic release size in the PR. A local
budget exception cannot waive a hosted size limit.

Bind the merged PR and SHA using the release PR number.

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
branch mismatch and any rerun.

```bash
gh workflow run release-candidate.yml --repo "$REPO" --ref main \
  -f expected_sha="$RELEASE_SHA" -f release_pr="$RELEASE_PR"
```

Wait for that dispatched `release-candidate.yml` attempt-1 run on `$RELEASE_SHA`
to reach `status == "completed"` and `conclusion == "success"` before resolving
it via paginated `gh api` plus `scripts/release_candidate.py resolve-run`,
downloading `code-mower-candidate`, and verifying `candidate.json` and
`rehearsal.json` (per [PyPI Release Runbook](pypi-release.md)).

```bash
WORKTREE_DIR="$(mktemp -d)/v210-release"
git fetch origin "$RELEASE_SHA"
git worktree add --detach "$WORKTREE_DIR" "$RELEASE_SHA"
cd "$WORKTREE_DIR"
scripts/dev-python -m venv .venv
.venv/bin/python -m pip install 'PyYAML>=6.0' 'packaging>=23.2'
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
CANDIDATE_RUN_ID="$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | .venv/bin/python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)"
[[ "$CANDIDATE_RUN_ID" =~ ^[0-9]+$ ]]
CANDIDATE_DIR="$PWD/v210-candidate-$CANDIDATE_RUN_ID"
gh run download "$CANDIDATE_RUN_ID" --repo "$REPO" \
  --name code-mower-candidate --dir "$CANDIDATE_DIR"
.venv/bin/python scripts/release_candidate.py verify --dist "$CANDIDATE_DIR" \
  --source-sha "$RELEASE_SHA" --require-candidate
.venv/bin/python - "$CANDIDATE_DIR" "$RELEASE_PR" "$RELEASE_SHA" <<'PY'
from pathlib import Path
import sys
from scripts.release_candidate import verify, verify_rehearsal
dist = Path(sys.argv[1])
manifest = verify(dist, sys.argv[3], candidate=True)
if manifest["release_pr"] != int(sys.argv[2]):
    raise SystemExit("Candidate belongs to a different PR")
verify_rehearsal(dist, manifest)
PY
```

`candidate.json` and `rehearsal.json` must bind the release PR, source SHA,
artifact digests, inventories, and every installed-wheel rehearsal. Publication
downloads those retained bytes and does not rebuild them.

## 3. Qualify the exact candidate

Check the retained wheel SHA-256 against `candidate.json`. Use a clean
Python 3.12 environment with `PYTHONPATH` unset and an offline wheelhouse.
Require a fresh install without uv or pipx, `code-mower 2.1.0`, imports from
`site-packages` and optional extras absent. Exercise the remote observer,
safe init previews, `--help-all` and offline `code-mower smoke`.

Rehearse an upgrade from v2.0.0 and a disposable rollback. Verify synthetic
operator state before and after each change. Check the baseline SHA-256 values.

- Wheel `3e69a0243b22afdcf1330b32e33b8b8282809c49de80689a5547dee852acf36c`
- Sdist `ea716fe4458b18c431ca10268215ac048dc2c4308b259a2ac3814aadbb99412e`

Run the [evidence matrix](v210-qualification.md#required-observations) against
the exact `$RELEASE_SHA`. Include `tests/lineage_consumer_fixtures.py` with
preflight tests. Distinguish installed-wheel checks from checkout-backed tests.

| Area | PRs to verify |
| --- | --- |
| Live Lever-3 `active_pr_ops` permissions, App introspection, and hybrid zero-workflow migration | #1388, #1397, #1400 |
| 51-case benchmark corpus, recall parity calibration, and Antigravity 3rd peer lane promotion | #1387, #1392, #1396, #1399, #1401 |
| v2-by-default `init`, cloud policy sync, runner env sync, transient retry, fleet heartbeat, and pin sync | #1385, #1389, #1390, #1391, #1393, #1394, #1395 |

## 4. Run one bounded private Slack telemetry canary

Recheck Board, Graphify, basic Slack lifecycle and the metadata-only,
capability-gated lifecycle-summary contract. Reconcile local and hosted
outcomes. Verify the optional App operations separately. Keep private
records local. If paid work is needed, obtain numeric per-task and
aggregate campaign ACU limits first. Record provider exit, authorized usage
and settled usage separately.

## 5. Soak and independent adoption

Soak unchanged artifacts for at least 24 hours. Obtain two independent installation
or upgrade passes during this interval. Any source or packaged-document change
restarts qualification. Record the reason, risk, independent evidence and
rollback plan on #1384 before an owner-approved shorter soak.

## 6. Owner decision, unchanged tag, and publication

Recheck the merged PR, review, CI, gate, unique candidate run, manifests,
artifact digests, adoption evidence, soak and current PyPI state. Record
explicit repository-owner approval for tagging and publication on #1384.

### Tag and publish unchanged bytes

Tag the release merge SHA and run no-publish verification first.

```bash
git fetch origin "$RELEASE_SHA"
test "$(gh pr view "$RELEASE_PR" --repo "$REPO" --json mergeCommit --jq '.mergeCommit.oid')" = "$RELEASE_SHA"
.venv/bin/python src/code_mower/release_identity.py --tag v2.1.0
git tag -a v2.1.0 "$RELEASE_SHA" -m 'Code Mower v2.1.0'
git push origin refs/tags/v2.1.0
test "$(git rev-list -n 1 v2.1.0)" = "$RELEASE_SHA"
test "$(git ls-remote origin 'refs/tags/v2.1.0^{}' | cut -f1)" = "$RELEASE_SHA"
gh workflow run release.yml --repo "$REPO" --ref v2.1.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=false
```

Wait for that exact verification run to succeed with both publish jobs
skipped. Check the wheel and sdist in `code-mower-dist` against the digests
in `candidate.json`. Confirm `resolve-run` still selects the same unique run
before dispatching production PyPI publication.

```bash
gh workflow run release.yml --repo "$REPO" --ref v2.1.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=true
```

Require the production run to succeed with only `publish-pypi` publishing.
Verify both canonical PyPI digests and recheck the remote tag and candidate.
Set `CODE_MOWER_TESTPYPI_PUBLISH` and `CODE_MOWER_PYPI_PUBLISH` to `false`
and verify both values before creating the GitHub Release. Attach the retained
wheel and sdist and use `docs/v210-release-notes.md`. Confirm the release
event resolves the same candidate and skips both publication jobs.

## 7. Independent canonical reinstall and closeout

In a clean environment with caches and extra indexes disabled, download
`code-mower==2.1.0` from canonical PyPI. Compare both artifacts byte-for-byte
with the GitHub downloads and the retained pair. Install the wheel, verify
`code-mower --version` prints `code-mower 2.1.0` and repeat offline smoke.
Record the release SHA, candidate and publication run IDs, release-event
verification, artifact digests and sanitized reinstall evidence
on #1384 and the GitHub Release.
