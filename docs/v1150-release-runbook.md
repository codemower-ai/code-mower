# v1.15.0 immutable candidate and publication runbook

The release PR performs no tag or package publication. Qualification consumes
the exact retained candidate built from its merge SHA. Index commands select
`code-mower==1.15.0` only after publication.

## 0. Prove the release entry gates

The v1.6.x, v1.7.0, v1.8.0, v1.9.0, v1.10.0, v1.11.x, v1.12.0, and v1.14.0
entry gates remain closed: Board clarity #1063, audit-history hardening #1104,
hosted capability tracking #978, v1.7.0 release #1194, v1.8.0 release #1218,
v1.9.0 release #1241, v1.10.0 release #1248, v1.11.0 release #1261, v1.11.1
release #1263, v1.11.2 release #1266, v1.12.0 release #1279, and v1.14.0
release #1306 are complete. Recheck the hosted production capability before
candidate dispatch. Require the exact accepted contract identity already
qualified for v1.6.0. A stale response, `accepting: false`, or a changed
schema, version, or digest reopens the gate.

Confirm v1.14.0 (#1307, `b6b3c48b445af00d5cceaa2d370b1f9f3955375d`), #1308
(`e270b8e782f86d6cabbb5335b7831033c06f0489`, Closes #1299), #1309
(`f84482295099cf11ecaf7cb89415d46fef826edd`, Closes #1300), #1315
(`c8bb80aee39ec15fd5ac0be7b45cbd20f22d60de`, Closes #1178), #1316
(`4b9a3d2bbf9ea0f5f09a0219b71baae35b5b4cec`, Closes #1301), #1314
(`d733334e03f2c0f345156f2bed88832696ce72ba`), #1317
(`f609f39ea6082c2f184a25ce55c294150e46a062`), #1318
(`7a03c63a9c197f0f22765bb8d0782818e24be262`, Supersedes #1289), #1311
(`1c794632bb5f3f6d4a3ebf0c102b1c14006e67cf`), #1312
(`e93683bc91c43e1577d61c4c71d9a3a147f00b0f`), #1313
(`8945922b5e4c96d5e695f15c999fc43b0eb64bb4`), #1310
(`845c53e165ff660c68397a177880b7a64a682fff`, Closes #1305), and #1319
(`7c01f286052abda06024927b868f616b215fb1ae`) are ancestors of the prospective
release head.

## 1. Review and merge the release PR

Require one writer, an independent exact-head audit with no P0, P1, or P2
findings, full Python 3.12 through 3.14 CI (triggered automatically on
`release/*`), documentation lifecycle and rendering checks, package projection
and wheel rehearsal, release-integrity checks, and the authoritative gate.
Bind the merged PR and SHA:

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

Wait for that dispatched `release-candidate.yml` attempt-1 run on `$RELEASE_SHA`
to reach `status == "completed"` and `conclusion == "success"` before resolving
it via paginated `gh api` plus `scripts/release_candidate.py resolve-run`,
downloading `code-mower-candidate`, and verifying `candidate.json` and
`rehearsal.json` (per [PyPI Release Runbook](pypi-release.md)):

```bash
WORKTREE_DIR="$(mktemp -d)/v1150-release"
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
CANDIDATE_DIR="$PWD/v1150-candidate-$CANDIDATE_RUN_ID"
gh run download "$CANDIDATE_RUN_ID" --repo "$REPO" \
  --name code-mower-candidate --dir "$CANDIDATE_DIR"
.venv/bin/python scripts/release_candidate.py verify --dist "$CANDIDATE_DIR" \
  --source-sha "$RELEASE_SHA" --require-candidate
PR_JSON="$(gh pr view "$RELEASE_PR" --repo "$REPO" --json state,mergeCommit)"
.venv/bin/python -c \
  'import json, pathlib, sys; from scripts.release_candidate import verify_rehearsal; dist = pathlib.Path(sys.argv[1]); cand = json.loads((dist / "candidate.json").read_text(encoding="utf-8")); pr = json.loads(sys.argv[4]); assert int(cand["release_pr"]) == int(sys.argv[2]) and cand["source_sha"] == sys.argv[3] and pr["state"] == "MERGED" and pr["mergeCommit"]["oid"] == sys.argv[3], (cand, pr); verify_rehearsal(dist, cand)' \
  "$CANDIDATE_DIR" "$RELEASE_PR" "$RELEASE_SHA" "$PR_JSON"
```

`candidate.json` and `rehearsal.json` must bind the release PR, source SHA,
artifact digests, inventories, and every installed-wheel rehearsal. Publication
downloads those retained bytes and does not rebuild them.

## 3. Qualify the exact candidate

Use disposable environments and the retained wheel for:

- a fresh install without uv or pipx using Python 3.12;
- an upgrade from v1.14.0 with state preservation and disposable rollback;
- the checkout-free remote observer and safe init paths (including
  `code-mower init --profile thin --dry-run`,
  `code-mower init --cloud-audit-ubuntu --dry-run`,
  `code-mower replay --benchmark --list`,
  `code-mower doctor --fleet --help`, and
  `code-mower agent sync-rules --help`);
- offline installed-wheel verification in a clean temporary Python 3.12 venv
  under a scrubbed `env -i` environment with `PYTHONPATH` unset verifying
  retained `code_mower-1.15.0-py3-none-any.whl` SHA-256 against `candidate.json`,
  installing the retained wheel and runtime dependencies from a local wheelhouse
  (`code-mower --version` prints `code-mower 1.15.0`, `code_mower.__file__`
  resolves inside venv `site-packages`), and running `git archive "$RELEASE_SHA"`-extracted
  `tests/test_self_update.py`, `tests/test_runners.py`,
  `tests/test_doctor_fleet.py`, `tests/test_preflight.py`,
  `tests/test_codex_audit_pr.py`, and `tests/test_claude_audit_pr.py` (with
  `tests/lineage_consumer_fixtures.py`);
- checkout-backed exact-`$RELEASE_SHA` worktree verification of
  `tests/test_github_app_policy_parity.py`,
  `tests/test_github_app_pr_ops_parity.py`, `tests/test_cloud_audit_lane.py`,
  `tests/test_calibration_suite.py`, `tests/test_p2_cap.py`,
  `tests/test_p2_gate_wiring.py`, `tests/test_builder_lineage.py`,
  `tests/test_agent_setup.py`, and `tests/test_agent_sync_rules.py`;
- Board, Graphify, GitHub App gate, basic Slack lifecycle, metadata-only
  privacy, and capability-gated lifecycle-summary regression checks; and
- two independent installation or upgrade passes in clean environments.

## 4. Run one bounded private Slack telemetry canary

Revalidate the accepted v1.6.0 bounded private Slack telemetry canary and local
versus hosted reconciliation. Because v1.15.0 does not expand the Slack,
privacy, cloud, or hosted service-contract boundaries, do not create paid
provider work unless comparison with v1.14.0 finds an unexpected provider,
privacy, cloud, or service-contract change. If new provider work becomes
necessary, obtain a numeric task and aggregate campaign ACU cap first, and
record provider exit, authorized usage, and settled usage as separate facts.
Record only public identifiers and sanitized outcomes.

## 5. Soak and independent adoption

Keep candidate bytes unchanged for at least 24 hours after the immutable
candidate is built and available (and after the final source change). During
the interval, obtain the two independent installation or upgrade passes
required above. A source or packaged-document change restarts qualification. If
a shortened soak is requested, record the reason, risk, independent evidence,
and rollback plan on #1159 before publication.

## 6. Owner decision, unchanged tag, and publication

Before creating tag `v1.15.0`, complete all pre-tag gates on #1159: recheck the
release PR, independent review, CI, authoritative gate, candidate digests,
`rehearsal.json` verification, soak decision, adoption passes, and current PyPI
state; re-verify release identity
(`.venv/bin/python src/code_mower/release_identity.py --tag v1.15.0`) and unique
`resolve-run` candidate identity on `$RELEASE_SHA`; and record explicit
repository-owner approval on #1159 authorizing tagging and PyPI publication.

### Tag and publish unchanged bytes

Tag the release merge SHA and run no-publish verification first:

```bash
git fetch origin "$RELEASE_SHA"
test "$(gh pr view "$RELEASE_PR" --repo "$REPO" --json mergeCommit --jq '.mergeCommit.oid')" = "$RELEASE_SHA"
.venv/bin/python src/code_mower/release_identity.py --tag v1.15.0
git tag -a v1.15.0 "$RELEASE_SHA" -m 'Code Mower v1.15.0'
git push origin refs/tags/v1.15.0
test "$(git rev-list -n 1 v1.15.0)" = "$RELEASE_SHA"
gh workflow run release.yml --repo "$REPO" --ref v1.15.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=false
```

Wait for that exact no-publish verification run (`VERIFY_RUN_ID`) to succeed
with both publish jobs skipped and `code-mower-dist` matching `candidate.json`
byte-for-byte, confirm `resolve-run` uniqueness, and dispatch production PyPI
publication:

```bash
gh workflow run release.yml --repo "$REPO" --ref v1.15.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=true
```

Wait for that exact production publication run (`PUBLISH_RUN_ID`) to succeed
with `publish-pypi == "success"` and `publish-testpypi == "skipped"`, confirm
canonical PyPI serves the exact wheel and sdist SHA-256 digests recorded in
`candidate.json`, confirm `CODE_MOWER_TESTPYPI_PUBLISH` and
`CODE_MOWER_PYPI_PUBLISH` are explicitly `false`, confirm the remote
`refs/tags/v1.15.0` commit matches `$RELEASE_SHA`, and create the GitHub
Release with the retained wheel and sdist plus immutable
`docs/v1150-release-notes.md`. Require the triggered `release`-event run to
derive and verify the same candidate via
`scripts/release_candidate.py resolve-run` and complete with both publication
jobs skipped. Compare downloaded GitHub and canonical PyPI assets
byte-for-byte.

## 7. Independent canonical reinstall and closeout

On a clean environment without cache or extra indexes, download
`code-mower==1.15.0` from canonical PyPI under scrubbed pip isolation
(`PIP_CONFIG_FILE=/dev/null`, `PIP_NO_CACHE_DIR=1`,
`PIP_INDEX_URL=https://pypi.org/simple/`), verify artifact digests against
`candidate.json`, verify `code-mower --version` (`code-mower 1.15.0`), test
`code-mower self-update --version 1.15.0 --sync-rules --runners-host <host>`
and `code-mower doctor --fleet`, and record the release SHA, candidate run ID,
publication and release-event run IDs, artifact digests, and reinstall evidence
on #1159 and the GitHub Release.
