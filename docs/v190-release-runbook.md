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

Confirm #1221, #1222, #1226, #1227, #1233, #1234, and #1240 are
ancestors of the prospective release head.

## 1. Review and merge the release PR

Require one writer, an independent exact-head audit with no P0, P1, or P2
findings, full Python 3.12 through 3.14 CI (triggered automatically on
`release/*`), documentation lifecycle and rendering checks, package projection
and wheel rehearsal, release-integrity checks, and the authoritative gate.
Confirm #1221, #1222, #1226, #1227, #1233, #1234, and #1240 are
ancestors, then bind the merged PR and SHA:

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

Check out the exact merge SHA first so local `scripts/release_candidate.py` and
`release.yml` match `v1.9.0`, then resolve the unique attempt-1 candidate run
via paginated `gh api` plus `scripts/release_candidate.py resolve-run`,
download it, and verify it before qualification begins:

```bash
git fetch origin "$RELEASE_SHA"
git checkout --detach "$RELEASE_SHA"
test "$(git rev-parse HEAD)" = "$RELEASE_SHA"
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
python -c \
  'import json, pathlib, sys; from scripts.release_candidate import verify_rehearsal; dist = pathlib.Path(sys.argv[1]); verify_rehearsal(dist, json.loads((dist / "candidate.json").read_text(encoding="utf-8")))' \
  "$CANDIDATE_DIR"
```

`candidate.json` and `rehearsal.json` must bind the release PR, source SHA,
artifact digests, inventories, and every installed-wheel rehearsal. Publication
downloads those retained bytes and does not rebuild them.

## 3. Qualify the exact candidate

Use disposable environments and the retained wheel for:

- a fresh install without uv or pipx using Python 3.12;
- an upgrade from v1.8.0 with state preservation and disposable rollback;
- the checkout-free remote observer and safe init paths;
- installed-wheel offline verification of `code-mower self-update`
  (`self_update.py`, #1221, #1240) and `code-mower runners status / upgrade /
  add` (`runners.py`, #1240) covering automatic local `audit-runner-venv`
  upgrade, `--skip-runner-venv` opt-out, fail-closed handling of unmanaged or
  non-PyPI tool environments, `CODE_MOWER_PYTHON` venv containment, and
  secret-free token handling using a clean temporary venv installed from the
  retained wheel and executed outside the repository checkout (do not run live
  PyPI `code-mower self-update` or `code-mower runners upgrade` before
  publication, while canonical PyPI still serves `1.8.0` and reports
  `version_mismatch`);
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

Run the installed-wheel offline rehearsal for `self-update` and `runners` using
tests extracted directly from `$RELEASE_SHA` into a temporary directory outside
the repository checkout so `site-packages` from the retained wheel is tested
rather than a working tree or `src/`:

```bash
(
  set -euo pipefail
  PY312="$(command -v python3.12)"
  git fetch origin "$RELEASE_SHA"
  python scripts/release_candidate.py verify --dist "$CANDIDATE_DIR" \
    --source-sha "$RELEASE_SHA" --require-candidate
  python -c \
    'import json, pathlib, sys; from scripts.release_candidate import verify_rehearsal; dist = pathlib.Path(sys.argv[1]); verify_rehearsal(dist, json.loads((dist / "candidate.json").read_text(encoding="utf-8")))' \
    "$CANDIDATE_DIR"
  WHEEL="$CANDIDATE_DIR/code_mower-1.9.0-py3-none-any.whl"
  REHEARSAL_TMP="$(mktemp -d)"
  trap 'rm -rf "$REHEARSAL_TMP"' EXIT
  mkdir -p "$REHEARSAL_TMP/home" "$REHEARSAL_TMP/src_tests" "$REHEARSAL_TMP/wheelhouse"
  env -i HOME="$REHEARSAL_TMP/home" TMPDIR="$REHEARSAL_TMP" PATH="/usr/bin:/bin" \
    "$PY312" -I -c \
    'import hashlib, json, pathlib, sys; dist, wheel = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]); manifest = json.loads((dist / "candidate.json").read_text(encoding="utf-8")); expected = manifest["artifacts"][wheel.name]; actual = hashlib.sha256(wheel.read_bytes()).hexdigest(); assert actual == expected, (actual, expected); print(actual)' \
    "$CANDIDATE_DIR" "$WHEEL"
  git archive "$RELEASE_SHA" tests/test_self_update.py tests/test_runners.py \
    | tar -x -C "$REHEARSAL_TMP/src_tests"
  env -i HOME="$REHEARSAL_TMP/home" TMPDIR="$REHEARSAL_TMP" PATH="/usr/bin:/bin" \
    "$PY312" -I -m venv "$REHEARSAL_TMP/venv"
  env -i HOME="$REHEARSAL_TMP/home" TMPDIR="$REHEARSAL_TMP" PATH="/usr/bin:/bin" \
    PIP_CONFIG_FILE=/dev/null PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=https://pypi.org/simple/ \
    "$REHEARSAL_TMP/venv/bin/python" -I -m pip download --only-binary :all: \
    --dest "$REHEARSAL_TMP/wheelhouse" "$WHEEL" pytest
  rm -f "$REHEARSAL_TMP/wheelhouse"/code_mower-*.whl
  env -i HOME="$REHEARSAL_TMP/home" TMPDIR="$REHEARSAL_TMP" PATH="/usr/bin:/bin" \
    PIP_CONFIG_FILE=/dev/null PIP_NO_CACHE_DIR=1 PIP_NO_INDEX=1 \
    "$REHEARSAL_TMP/venv/bin/python" -I -m pip install --no-index \
    --find-links "$REHEARSAL_TMP/wheelhouse" "$WHEEL" pytest
  cd "$REHEARSAL_TMP"
  test "$(env -i HOME="$REHEARSAL_TMP/home" TMPDIR="$REHEARSAL_TMP" PATH="$REHEARSAL_TMP/venv/bin:/usr/bin:/bin" "$REHEARSAL_TMP/venv/bin/code-mower" --version)" = "code-mower 1.9.0"
  env -i HOME="$REHEARSAL_TMP/home" TMPDIR="$REHEARSAL_TMP" PATH="$REHEARSAL_TMP/venv/bin:/usr/bin:/bin" "$REHEARSAL_TMP/venv/bin/code-mower" self-update --help >/dev/null
  env -i HOME="$REHEARSAL_TMP/home" TMPDIR="$REHEARSAL_TMP" PATH="$REHEARSAL_TMP/venv/bin:/usr/bin:/bin" "$REHEARSAL_TMP/venv/bin/code-mower" runners --help >/dev/null
  env -i HOME="$REHEARSAL_TMP/home" TMPDIR="$REHEARSAL_TMP" PATH="$REHEARSAL_TMP/venv/bin:/usr/bin:/bin" "$REHEARSAL_TMP/venv/bin/python" -I -c \
    'import pathlib, sys, code_mower; p = pathlib.Path(code_mower.__file__).resolve(); assert p.is_relative_to(pathlib.Path(sys.argv[1]).resolve()), p' \
    "$REHEARSAL_TMP/venv"
  env -i HOME="$REHEARSAL_TMP/home" TMPDIR="$REHEARSAL_TMP" PATH="$REHEARSAL_TMP/venv/bin:/usr/bin:/bin" "$REHEARSAL_TMP/venv/bin/python" -I -m pytest -q \
    "$REHEARSAL_TMP/src_tests/tests/test_self_update.py" \
    "$REHEARSAL_TMP/src_tests/tests/test_runners.py"
)
```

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

Before creating tag `v1.9.0` or dispatching publication, complete and verify
all pre-tag gates on #1241 (matching [PyPI Release Runbook](pypi-release.md)):

1. Recheck the merged release PR, independent exact-head review, full Python
   3.12 through 3.14 CI, authoritative gate, candidate digests, soak decision,
   two independent installation or upgrade passes, and current PyPI state.
2. Complete independent cross-vendor exact-candidate audits and verification
   bound to the exact retained merge-SHA candidate (`$RELEASE_SHA` and
   `$CANDIDATE_RUN_ID`), and re-run release identity on that exact
   `$RELEASE_SHA` checkout (`python src/code_mower/release_identity.py --tag v1.9.0`).
3. Obtain explicit repository-owner approval on #1241 authorizing pushing the
   annotated `v1.9.0` tag and publishing the retained candidate to canonical
   PyPI.

### Tag and publish unchanged bytes

Only after completing the exact-candidate audits, re-checking release identity
on `$RELEASE_SHA`, and recording explicit owner approval on #1241, tag the
release merge SHA and run no-publish verification first:

```bash
git fetch origin "$RELEASE_SHA"
test "$(gh pr view "$RELEASE_PR" --repo "$REPO" --json mergeCommit --jq '.mergeCommit.oid')" = "$RELEASE_SHA"
test "$(git rev-parse HEAD)" = "$RELEASE_SHA"
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
test "$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)" = "$CANDIDATE_RUN_ID"
python scripts/release_candidate.py verify --dist "$CANDIDATE_DIR" \
  --source-sha "$RELEASE_SHA" --require-candidate
python -c \
  'import json, pathlib, sys; from scripts.release_candidate import verify_rehearsal; dist = pathlib.Path(sys.argv[1]); verify_rehearsal(dist, json.loads((dist / "candidate.json").read_text(encoding="utf-8")))' \
  "$CANDIDATE_DIR"
python src/code_mower/release_identity.py --tag v1.9.0
git tag -a v1.9.0 "$RELEASE_SHA" -m 'Code Mower v1.9.0'
git push origin refs/tags/v1.9.0
test "$(git rev-list -n 1 v1.9.0)" = "$RELEASE_SHA"
gh workflow run release.yml --repo "$REPO" --ref v1.9.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=false
```

Wait for that exact no-publish verification run (`VERIFY_RUN_ID`) to complete
with `conclusion == "success"` (confirming `release-identity`,
`build-distributions`, and `verify-distributions` succeeded while both publish
jobs were skipped), re-verify candidate uniqueness, and only then dispatch
production publication of the same candidate:

```bash
PY312="$(command -v python3.12)"
VERIFY_RUN_ID=REPLACE_WITH_NO_PUBLISH_VERIFY_RUN_ID
gh run watch "$VERIFY_RUN_ID" --repo "$REPO" --exit-status
gh api "repos/$REPO/actions/runs/$VERIFY_RUN_ID" \
  | env -i PATH="/usr/bin:/bin" "$PY312" -I -c \
    'import json, sys; run = json.load(sys.stdin); assert str(run["id"]) == sys.argv[1] and run["path"] == ".github/workflows/release.yml" and run["head_sha"] == sys.argv[2] and run["head_branch"] == "v1.9.0" and run["event"] == "workflow_dispatch" and run["status"] == "completed" and run["conclusion"] == "success", run' \
    "$VERIFY_RUN_ID" "$RELEASE_SHA"
gh run view "$VERIFY_RUN_ID" --repo "$REPO" \
  --json databaseId,workflowName,headSha,headBranch,event,status,conclusion,jobs \
  | env -i PATH="/usr/bin:/bin" "$PY312" -I -c \
    'import json, sys; run = json.load(sys.stdin); jobs = {j["name"]: j["conclusion"] for j in run["jobs"]}; assert str(run["databaseId"]) == sys.argv[1] and run["workflowName"] == "Code Mower Release" and run["headSha"] == sys.argv[2] and run["headBranch"] == "v1.9.0" and run["event"] == "workflow_dispatch" and run["status"] == "completed" and run["conclusion"] == "success" and jobs.get("release-identity") == "success" and jobs.get("build-distributions") == "success" and jobs.get("verify-distributions") == "success" and jobs.get("publish-testpypi") == "skipped" and jobs.get("publish-pypi") == "skipped", (run, jobs)' \
    "$VERIFY_RUN_ID" "$RELEASE_SHA"
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
test "$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)" = "$CANDIDATE_RUN_ID"
gh workflow run release.yml --repo "$REPO" --ref v1.9.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=true
```

Wait for the production publication run (`PUBLISH_RUN_ID`) to complete with
`conclusion == "success"` (confirming `release-identity`, `build-distributions`,
`verify-distributions`, and `publish-pypi` succeeded while `publish-testpypi`
was skipped), verify that canonical PyPI JSON lists both retained artifacts
with exact SHA-256 digests matching `$CANDIDATE_DIR/candidate.json`, confirm
release-event publish variables (`CODE_MOWER_TESTPYPI_PUBLISH` and
`CODE_MOWER_PYPI_PUBLISH`) are explicitly `false`, confirm the remote
`refs/tags/v1.9.0` commit matches `$RELEASE_SHA`, re-verify `$CANDIDATE_DIR`
(`candidate.json` + `rehearsal.json`), and re-verify via paginated `gh api`
plus `scripts/release_candidate.py resolve-run` that a unique attempt-1
candidate run exists for `$RELEASE_SHA` and matches `$CANDIDATE_RUN_ID` before
creating the GitHub Release:

```bash
PUBLISH_RUN_ID=REPLACE_WITH_PYPI_PUBLISH_RUN_ID
gh run watch "$PUBLISH_RUN_ID" --repo "$REPO" --exit-status
gh api "repos/$REPO/actions/runs/$PUBLISH_RUN_ID" \
  | env -i PATH="/usr/bin:/bin" "$PY312" -I -c \
    'import json, sys; run = json.load(sys.stdin); assert str(run["id"]) == sys.argv[1] and run["path"] == ".github/workflows/release.yml" and run["head_sha"] == sys.argv[2] and run["head_branch"] == "v1.9.0" and run["event"] == "workflow_dispatch" and run["status"] == "completed" and run["conclusion"] == "success", run' \
    "$PUBLISH_RUN_ID" "$RELEASE_SHA"
gh run view "$PUBLISH_RUN_ID" --repo "$REPO" \
  --json databaseId,workflowName,headSha,headBranch,event,status,conclusion,jobs \
  | env -i PATH="/usr/bin:/bin" "$PY312" -I -c \
    'import json, sys; run = json.load(sys.stdin); jobs = {j["name"]: j["conclusion"] for j in run["jobs"]}; assert str(run["databaseId"]) == sys.argv[1] and run["workflowName"] == "Code Mower Release" and run["headSha"] == sys.argv[2] and run["headBranch"] == "v1.9.0" and run["event"] == "workflow_dispatch" and run["status"] == "completed" and run["conclusion"] == "success" and jobs.get("release-identity") == "success" and jobs.get("build-distributions") == "success" and jobs.get("verify-distributions") == "success" and jobs.get("publish-pypi") == "success" and jobs.get("publish-testpypi") == "skipped", (run, jobs)' \
    "$PUBLISH_RUN_ID" "$RELEASE_SHA"
env -i PATH="/usr/bin:/bin" "$PY312" -I -c \
  'import json, pathlib, sys, urllib.request; manifest = json.loads((pathlib.Path(sys.argv[1]) / "candidate.json").read_text(encoding="utf-8")); pypi = json.loads(urllib.request.urlopen("https://pypi.org/pypi/code-mower/1.9.0/json", timeout=30).read()); by_name = {u["filename"]: u["digests"]["sha256"] for u in pypi["urls"] if not u.get("yanked")}; assert by_name == manifest["artifacts"], (by_name, manifest["artifacts"])' \
  "$CANDIDATE_DIR"
test "$(gh variable get CODE_MOWER_TESTPYPI_PUBLISH --repo "$REPO")" = "false"
test "$(gh variable get CODE_MOWER_PYPI_PUBLISH --repo "$REPO")" = "false"
python scripts/release_candidate.py verify --dist "$CANDIDATE_DIR" \
  --source-sha "$RELEASE_SHA" --require-candidate
python -c \
  'import json, pathlib, sys; from scripts.release_candidate import verify_rehearsal; dist = pathlib.Path(sys.argv[1]); verify_rehearsal(dist, json.loads((dist / "candidate.json").read_text(encoding="utf-8")))' \
  "$CANDIDATE_DIR"
TAG_COMMIT_SHA="$(gh api "repos/$REPO/commits/refs/tags/v1.9.0" --jq .sha)"
test "$TAG_COMMIT_SHA" = "$RELEASE_SHA"
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
test "$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)" = "$CANDIDATE_RUN_ID"
```

Create the GitHub Release with the verified retained wheel and sdist plus
immutable release notes, then wait for the triggered `event == "release"` run
(`RELEASE_EVENT_RUN_ID`) and confirm it derives and verifies the same candidate
via `scripts/release_candidate.py resolve-run` while skipping both publication
jobs:

```bash
RELEASE_EVENT_RUN_ID=REPLACE_WITH_RELEASE_EVENT_RUN_ID
gh run watch "$RELEASE_EVENT_RUN_ID" --repo "$REPO" --exit-status
gh api "repos/$REPO/actions/runs/$RELEASE_EVENT_RUN_ID" \
  | env -i PATH="/usr/bin:/bin" "$PY312" -I -c \
    'import json, sys; run = json.load(sys.stdin); assert str(run["id"]) == sys.argv[1] and run["path"] == ".github/workflows/release.yml" and run["head_sha"] == sys.argv[2] and run["head_branch"] == "v1.9.0" and run["event"] == "release" and run["status"] == "completed" and run["conclusion"] == "success", run' \
    "$RELEASE_EVENT_RUN_ID" "$RELEASE_SHA"
gh run view "$RELEASE_EVENT_RUN_ID" --repo "$REPO" \
  --json databaseId,workflowName,headSha,headBranch,event,status,conclusion,jobs \
  | env -i PATH="/usr/bin:/bin" "$PY312" -I -c \
    'import json, sys; run = json.load(sys.stdin); jobs = {j["name"]: j["conclusion"] for j in run["jobs"]}; assert str(run["databaseId"]) == sys.argv[1] and run["workflowName"] == "Code Mower Release" and run["headSha"] == sys.argv[2] and run["headBranch"] == "v1.9.0" and run["event"] == "release" and run["status"] == "completed" and run["conclusion"] == "success" and jobs.get("release-identity") == "success" and jobs.get("build-distributions") == "success" and jobs.get("verify-distributions") == "success" and jobs.get("publish-testpypi") == "skipped" and jobs.get("publish-pypi") == "skipped", (run, jobs)' \
    "$RELEASE_EVENT_RUN_ID" "$RELEASE_SHA"
```

Compare downloaded GitHub and canonical PyPI assets byte-for-byte.

## 7. Independent canonical reinstall and closeout

Download `code-mower==1.9.0` from canonical PyPI without cache or extra
indexes. Verify artifact digests, `code-mower --version`, installed metadata,
safe init, runner doctor, Board status, Graphify, and basic Slack. Then run the
post-publication `self-update` and disposable runner-venv `runners upgrade`
verification pinned strictly to `1.9.0` against canonical PyPI on a clean VM,
container, or macOS workstation with no pre-existing system-wide
`/etc/systemd/system` runner units (on Linux hosts with pre-existing system
units, `runners status` still scans `/etc/systemd/system` even under a fresh
`HOME`), without mutating any active production runner:

```bash
(
  set -euo pipefail
  PY312="$(command -v python3.12)"
  REINSTALL_BIN="$(command -v code-mower)"
  TMP_RUNNER_DIR="$(mktemp -d)"
  trap 'rm -rf "$TMP_RUNNER_DIR"' EXIT
  TMP_RUNNER_HOME="$TMP_RUNNER_DIR/home"
  TMP_RUNNER_VENV="$TMP_RUNNER_DIR/audit-runner-venv"
  mkdir -p "$TMP_RUNNER_HOME" "$TMP_RUNNER_DIR/v180"
  test "$(env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" PATH="/usr/bin:/bin" "$REINSTALL_BIN" --version)" = "code-mower 1.9.0"
  env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" PATH="/usr/bin:/bin" \
    "$PY312" -I -m venv "$TMP_RUNNER_VENV"
  env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" PATH="/usr/bin:/bin" \
    PIP_CONFIG_FILE=/dev/null PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=https://pypi.org/simple/ \
    "$TMP_RUNNER_VENV/bin/python" -I -m pip download --only-binary :all: --no-deps \
    --dest "$TMP_RUNNER_DIR/v180" code-mower==1.8.0
  V180_WHEEL="$TMP_RUNNER_DIR/v180/code_mower-1.8.0-py3-none-any.whl"
  env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" PATH="/usr/bin:/bin" \
    "$PY312" -I -c \
    'import hashlib, pathlib, sys; expected = "c9d5bd40f844d1dd38bac93da3ce5b8712b645c000d6cee781377f62f5609ddf"; actual = hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest(); assert actual == expected, (actual, expected)' \
    "$V180_WHEEL"
  env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" PATH="/usr/bin:/bin" \
    PIP_CONFIG_FILE=/dev/null PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=https://pypi.org/simple/ \
    "$TMP_RUNNER_VENV/bin/python" -I -m pip install "$V180_WHEEL"
  test "$(env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" PATH="/usr/bin:/bin" "$TMP_RUNNER_VENV/bin/python" -I -m code_mower.cli --version)" = "code-mower 1.8.0"
  env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" \
    PATH="$TMP_RUNNER_VENV/bin:/usr/bin:/bin" \
    PIP_CONFIG_FILE=/dev/null PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=https://pypi.org/simple/ \
    "$REINSTALL_BIN" runners upgrade --venv-path "$TMP_RUNNER_VENV" --target 1.9.0 --json \
    | env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" PATH="/usr/bin:/bin" \
      "$TMP_RUNNER_VENV/bin/python" -I -c \
      'import json, os, sys; data = json.load(sys.stdin); assert data["ok"] is True and data["status"] == "updated" and data["before_version"] == "1.8.0" and data["after_version"] == "1.9.0" and os.path.realpath(data["venv_path"]) == os.path.realpath(sys.argv[1]), data' \
      "$TMP_RUNNER_VENV"
  env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" \
    PATH="$TMP_RUNNER_VENV/bin:/usr/bin:/bin" \
    "$TMP_RUNNER_VENV/bin/code-mower" runners status --venv-path "$TMP_RUNNER_VENV" --json \
    | env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" PATH="/usr/bin:/bin" \
      "$TMP_RUNNER_VENV/bin/python" -I -c \
      'import json, os, sys; data = json.load(sys.stdin); assert data["ok"] is True and data["healthy"] is True and data["venv_exists"] is True and data["venv_version"] == "1.9.0" and data["version_drift"] is False and data["issues"] == [] and data.get("runners") == [] and os.path.realpath(data["venv_path"]) == os.path.realpath(sys.argv[1]), data' \
      "$TMP_RUNNER_VENV"
  env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" \
    PATH="$TMP_RUNNER_VENV/bin:/usr/bin:/bin" \
    "$TMP_RUNNER_VENV/bin/code-mower" self-update --version 1.9.0 --check --skip-runner-venv --json \
    | env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" PATH="/usr/bin:/bin" \
      "$TMP_RUNNER_VENV/bin/python" -I -c \
      'import json, sys; data = json.load(sys.stdin); assert data["ok"] is True and data["current_version"] == "1.9.0" and data["target_version"] == "1.9.0" and data["status"] == "up_to_date" and data["update_available"] is False, data'
  test "$(env -i HOME="$TMP_RUNNER_HOME" TMPDIR="$TMP_RUNNER_DIR" PATH="/usr/bin:/bin" "$TMP_RUNNER_VENV/bin/python" -I -m code_mower.cli --version)" = "code-mower 1.9.0"
)
```

Record the release SHA, candidate, soak decision, adoption passes, publication
and release-event run IDs, artifact digests, and reinstall evidence on #1241
and the GitHub Release. Close #1241 only after the public package and release
evidence agree.
