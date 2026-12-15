# v1.17.0 immutable candidate and publication runbook

The release PR performs no tag or package publication. Qualification consumes
the exact retained candidate built from its merge SHA. Index commands select
`code-mower==1.17.0` only after publication.

## 0. Prove the release entry gates

The v1.6.x, v1.7.0, v1.8.0, v1.9.0, v1.10.0, v1.11.x, v1.12.0, v1.14.0, v1.15.0,
and v1.16.0 entry gates remain closed: Board clarity #1063, audit-history
hardening #1104, hosted capability tracking #978, v1.7.0 release #1194, v1.8.0
release #1218, v1.9.0 release #1241, v1.10.0 release #1248, v1.11.0 release
#1261, v1.11.1 release #1263, v1.11.2 release #1266, v1.12.0 release #1279,
v1.14.0 release #1306, v1.15.0 release #1159, and v1.16.0 release #1323 are
complete. Recheck the hosted production capability before candidate dispatch.
Require the exact accepted contract identity already qualified for v1.6.0. A
stale response, `accepting: false`, or a changed schema, version, or digest
reopens the gate.

Confirm v1.16.0 (#1331, `26361d9461ab24faf9be61fb5260f3ceeace1646`), #1330
(`46455fe4973adeb3e616eec4241abf76becc440b`), #1333
(`5d7a76d825e65619ce1e0d63fcf90283accb7722`), #1335
(`ab3b40c8a16fb2baadb94738febcf878d2b346db`), #1334
(`5ca5e06037bc574dac01ec9131e1996906a98952`), #1339
(`6c7c6947ce3bd997641e54d531aa98a27ab3c91f`), #1336
(`a1bf0d33311eb3c5b58d885d876e37acdbaa32e8`), #1340
(`25d59728f6cbad290510db77d4ce669af10710fc`), #1341
(`edfdbe5918f4649af1786287d1cc38578bb5a14e`), #1343
(`e7618e408277d35cad862a7c87e3283583e2e755`), #1342
(`bb97e5551380b92263a223805f09aa20ae49a16e`), #1337
(`dc6cd36bf67158280d99f9580e50b26592cc5c2d`), and #1338
(`4df5427fd48065dea5931a62f0cdc2f1a771b056`) are ancestors of the prospective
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
WORKTREE_DIR="$(mktemp -d)/v1170-release"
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
CANDIDATE_DIR="$PWD/v1170-candidate-$CANDIDATE_RUN_ID"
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
- an upgrade from v1.16.0 with state preservation and disposable rollback;
- the checkout-free remote observer and safe init paths (including
  `code-mower init --profile thin --dry-run`,
  `code-mower policy show --help`,
  `code-mower gate explain --help`,
  `code-mower decide --help`,
  `code-mower fleet --help`, and
  `code-mower doctor --fleet --help`);
- offline installed-wheel verification in a clean temporary Python 3.12 venv
  under a scrubbed `env -i` environment with `PYTHONPATH` unset verifying
  retained `code_mower-1.17.0-py3-none-any.whl` SHA-256 against `candidate.json`,
  installing the retained wheel and runtime dependencies from a local wheelhouse
  (`code-mower --version` prints `code-mower 1.17.0`, `code_mower.__file__`
  resolves inside venv `site-packages`), and running `git archive "$RELEASE_SHA"`-extracted
  `tests/test_doctor_fleet.py`, `tests/test_mcp_server.py`,
  `tests/test_preflight.py`, `tests/test_delta_audit.py`, and
  `tests/test_delta_prompt.py` (with `tests/lineage_consumer_fixtures.py`);
- checkout-backed exact-`$RELEASE_SHA` worktree verification of
  `tests/test_policy_profiles.py`, `tests/test_decisions.py`,
  `tests/test_github_app.py`, `tests/test_github_app_policy_parity.py`,
  `tests/test_zero_pat_agent_labeler.py`, `tests/test_ephemeral_runner_home.py`,
  `tests/test_provider_runners_process.py`, `tests/test_replay.py`,
  `tests/test_reviewer_spend.py`, `tests/test_calibration_benchmark.py`, and
  `tests/test_calibration_suite.py`;
- Board, Graphify, GitHub App gate, basic Slack lifecycle, metadata-only
  privacy, and capability-gated lifecycle-summary regression checks; and
- two independent installation or upgrade passes in clean environments.

## 4. Run one bounded private Slack telemetry canary

Revalidate the accepted v1.6.0 bounded private Slack telemetry canary and local
versus hosted reconciliation. Because v1.17.0 does not expand the Slack,
privacy, cloud, or hosted service-contract boundaries, do not create paid
provider work unless comparison with v1.16.0 finds an unexpected provider,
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
and rollback plan on #1332 before publication.

## 6. Owner decision, unchanged tag, and publication

Before creating tag `v1.17.0`, complete all pre-tag gates on #1332: recheck the
release PR, independent review, CI, authoritative gate, candidate digests,
`rehearsal.json` verification, soak decision, adoption passes, and current PyPI
state; re-verify release identity
(`.venv/bin/python src/code_mower/release_identity.py --tag v1.17.0`) and unique
`resolve-run` candidate identity on `$RELEASE_SHA`; and record explicit
repository-owner approval on #1332 authorizing tagging and PyPI publication.

### Tag and publish unchanged bytes

Tag the release merge SHA and run no-publish verification first:

```bash
git fetch origin "$RELEASE_SHA"
test "$(gh pr view "$RELEASE_PR" --repo "$REPO" --json mergeCommit --jq '.mergeCommit.oid')" = "$RELEASE_SHA"
.venv/bin/python src/code_mower/release_identity.py --tag v1.17.0
git tag -a v1.17.0 "$RELEASE_SHA" -m 'Code Mower v1.17.0'
git push origin refs/tags/v1.17.0
test "$(git rev-list -n 1 v1.17.0)" = "$RELEASE_SHA"
gh workflow run release.yml --repo "$REPO" --ref v1.17.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=false
```

Wait for that exact no-publish verification run (`VERIFY_RUN_ID`) to succeed
with both publish jobs skipped and `code-mower-dist` matching `candidate.json`
byte-for-byte, confirm `resolve-run` uniqueness, and dispatch production PyPI
publication:

```bash
gh workflow run release.yml --repo "$REPO" --ref v1.17.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=true
```

Wait for that exact production publication run (`PUBLISH_RUN_ID`) to succeed
with `publish-pypi == "success"` and `publish-testpypi == "skipped"`, confirm
canonical PyPI serves the exact wheel and sdist SHA-256 digests recorded in
`candidate.json`, confirm `CODE_MOWER_TESTPYPI_PUBLISH` and
`CODE_MOWER_PYPI_PUBLISH` are explicitly `false`, confirm the remote
`refs/tags/v1.17.0` commit matches `$RELEASE_SHA`, and create the GitHub
Release with the retained wheel and sdist plus immutable
`docs/v1170-release-notes.md`. Require the triggered `release`-event run to
derive and verify the same candidate via
`scripts/release_candidate.py resolve-run` and complete with both publication
jobs skipped. Compare downloaded GitHub and canonical PyPI assets
byte-for-byte.

## 7. Independent canonical reinstall and closeout

On a clean environment without cache or extra indexes, download
`code-mower==1.17.0` from canonical PyPI under scrubbed pip isolation
(`PIP_CONFIG_FILE=/dev/null`, `PIP_NO_CACHE_DIR=1`,
`PIP_INDEX_URL=https://pypi.org/simple/`), verify artifact digests against
`candidate.json`, verify `code-mower --version` (`code-mower 1.17.0`), test
`code-mower self-update --version 1.17.0 --sync-rules --runners-host <host>`,
`code-mower fleet upgrade --target-ref v1.17.0`, and `code-mower doctor --fleet`,
and record the release SHA, candidate run ID, publication and release-event run
IDs, artifact digests, and reinstall evidence on #1332 and the GitHub Release.
