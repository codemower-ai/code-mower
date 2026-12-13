# v1.12.0 immutable candidate and publication runbook

The release PR performs no tag or package publication. Qualification consumes
the exact retained candidate built from its merge SHA. Index commands select
`code-mower==1.12.0` only after publication.

## 0. Prove the release entry gates

The v1.6.x, v1.7.0, v1.8.0, v1.9.0, v1.10.0, v1.11.0, v1.11.1, and v1.11.2
entry gates remain closed: Board clarity #1063, audit-history hardening #1104,
hosted capability tracking #978, v1.7.0 release #1194, v1.8.0 release #1218,
v1.9.0 release #1241, v1.10.0 release #1248, v1.11.0 release #1261, v1.11.1
release #1263, and v1.11.2 release #1266 are complete. Recheck the hosted
production capability before candidate dispatch. Require the
exact accepted contract identity already qualified for v1.6.0. A stale response,
`accepting: false`, or a changed schema, version, or digest reopens the gate.

Confirm v1.11.2 (#1271, `7c9bdcb1aa5e963c35773912dafb06df3aa0b843`), #1276
(`2ffa067f6ffdadb9df0185c0d0ee2ffd64ea7bad`), #1272
(`4edab8d7ed7ab46019a1c1cdd7757a47278b3b0c`), #1278
(`04cda7a419462e93daf7bd5cf89af8e019fd5f7b`), #1277
(`dd3c55384b1aea48bdd44d2c472de72492e88805`), #1280
(`e1c7679db3ce690612ebb888dc50387fa25684d6`, Ref #1273), #1281
(`0bde83665550e838cf943e1f47050f02c79aa099`, Ref #1274, #1270), and #1282
(`b5562af076ee69829f482a293b585950ac250819`, Ref #1275, #1268) are ancestors of
the prospective release head.

## 1. Review and merge the release PR

Require one writer, an independent exact-head audit with no P0, P1, or P2
findings, full Python 3.12 through 3.14 CI (triggered automatically on
`release/*`), documentation lifecycle and rendering checks, package projection
and wheel rehearsal, release-integrity checks, and the authoritative gate.
Confirm v1.11.2 (#1271, `7c9bdcb1`), #1276 (`2ffa067f`), #1272 (`4edab8d7`),
#1278 (`04cda7a4`), #1277 (`dd3c5538`), #1280 (`e1c7679d`, Ref #1273), #1281
(`0bde8366`, Ref #1274, #1270), and #1282 (`b5562af0`, Ref #1275, #1268) are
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

Create a clean detached worktree at `$RELEASE_SHA` so local release tooling
matches `v1.12.0`, resolve the unique attempt-1 candidate run via paginated
`gh api` plus `scripts/release_candidate.py resolve-run`, download the retained
candidate, and verify both `candidate.json` and `rehearsal.json` (per
[PyPI Release Runbook](pypi-release.md)):

```bash
WORKTREE_DIR="$(mktemp -d)/v1120-release"
git fetch origin "$RELEASE_SHA"
git worktree add --detach "$WORKTREE_DIR" "$RELEASE_SHA"
cd "$WORKTREE_DIR"
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
CANDIDATE_RUN_ID="$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)"
[[ "$CANDIDATE_RUN_ID" =~ ^[0-9]+$ ]]
CANDIDATE_DIR="$PWD/v1120-candidate-$CANDIDATE_RUN_ID"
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
- an upgrade from v1.11.2 with state preservation and disposable rollback;
- the checkout-free remote observer and safe init paths (including
  `code-mower init --profile thin --dry-run` and
  `code-mower companion init --help`);
- offline installed-wheel verification in a clean temporary Python 3.12 venv
  under a scrubbed `env -i` environment with `PYTHONPATH` unset: first verify
  the retained `code_mower-1.12.0-py3-none-any.whl` SHA-256 against
  `candidate.json`, install only the retained wheel and its runtime
  dependencies offline from a pre-staged local wheelhouse (with any
  `code_mower-*.whl` removed from the wheelhouse), and complete the
  base-install check (`code-mower --version` prints `code-mower 1.12.0`,
  `code_mower.__file__` resolves from the venv `site-packages` outside the
  checkout, and `code-mower self-update --help` / `runners --help` /
  `companion --help` / `init --help` succeed with no test or optional extras
  installed); then, separately after the base-install check, install pre-staged
  `pytest` and its dependency wheels offline from the local wheelhouse
  (`--no-index --find-links`) into that rehearsal venv and run
  `git archive "$RELEASE_SHA"`-extracted `tests/test_self_update.py`,
  `tests/test_runners.py`, `tests/test_preflight.py`,
  `tests/test_codex_audit_pr.py`, and `tests/test_claude_audit_pr.py`
  (extracting shared helper `tests/lineage_consumer_fixtures.py` alongside
  them) via `python -P -m pytest` (reserving live PyPI `self-update` and
  `runners upgrade` checks for post-publication Section 7, since
  pre-publication PyPI still serves `1.11.2`);
- `agy 1.5.30` Antigravity CLI runner Google-family model pinning,
  `unsandboxed(*)` denial, provenance alignment, and full-diff UTF-8
  byte-offset citation checks (#1272 at `4edab8d7`), opt-in Antigravity lane
  in local `preflight` and pairwise/multi-lane `replay` with Git 2.41+
  `--attr-source` diff isolation (#1277 at `dd3c5538`), plus opt-in
  `CODE_MOWER_DELTA_CONTEXT` forwarding and structured delta findings (#1276
  at `2ffa067f`, #1278 at `04cda7a4`) via exact-`$RELEASE_SHA`
  `tests/test_antigravity_cli_audit_pr.py`, `tests/test_preflight.py`,
  `tests/test_replay.py`, `tests/test_provider_local_cli.py`, and
  `tests/test_campaign_adapters.py`;
- `clear-stale` loud `*_BOT_AUTHORS` `::warning::` annotations, automatic
  `code-mower upgrade` human-owner validation, and `code-mower-local-review`
  dispatch payload scoping (#1273 / PR #1280 at `e1c7679d`),
  `local-cli-audit.yml` `prepare`-stage matrix filtering, `opened`
  `clear-stale` triggers, `agent-pr-labeler` hardening, custom clear-stale
  lane labels, and `checks: read` on `code-mower-thin.yml.j2` and
  `code-mower-gate-reusable.yml` (#1274, #1270 / PR #1281 at `0bde8366`), plus
  `p2_gate_bridge.py` `@<ref>` matching, explicit `ci_workflows: []` zero-CI
  repo P2 graduation, and `p2_cap.py` relocation provenance / path-escalated
  cap hardening (#1275, #1268 / PR #1282 at `b5562af0`) via exact-`$RELEASE_SHA`
  `tests/test_clear_stale.py`, `tests/test_sync_race_1264.py`,
  `tests/test_audit_publication.py`, `tests/test_upgrade.py`,
  `tests/test_thin_profile.py`, `tests/test_agent_rules.py`,
  `tests/test_init_build_loop.py`, `tests/test_p2_cap.py`,
  `tests/test_p2_graduation.py`, and `tests/test_p2_gate_wiring.py`;
- regression coverage for `v1.11.x` single-owner workflow separation, delta
  fix-round audits, companion-bot scaffolding, and reverse-paginated GraphQL
  `timelineItems` `gate:override` verification via exact-`$RELEASE_SHA`
  `tests/test_delta_envelope.py`, `tests/test_delta_prompt.py`,
  `tests/test_delta_live_wiring.py`, `tests/test_companion_init.py`,
  `tests/test_companion_bots.py`, `tests/test_gate_timeline_graphql.py`, and
  `tests/test_lineage_producer_artifacts.py`;
- Board, Graphify, GitHub App gate, basic Slack lifecycle, metadata-only
  privacy, and capability-gated lifecycle-summary regression checks; and
- two independent installation or upgrade passes in clean environments.

## 4. Run one bounded private Slack telemetry canary

Revalidate the accepted v1.6.0 bounded private Slack telemetry canary and local
versus hosted reconciliation. Because v1.12.0 does not expand the Slack,
privacy, cloud, or hosted service-contract boundaries, do not create paid
provider work unless comparison with v1.11.2 finds an unexpected provider,
privacy, cloud, or service-contract change. If new provider work becomes
necessary, obtain a numeric task and aggregate campaign ACU cap first, and
record provider exit, authorized usage, and settled usage as separate facts.
Record only public identifiers and sanitized outcomes.

## 5. Soak and independent adoption

Keep candidate bytes unchanged for at least 24 hours after the final source
change. During the interval, obtain the two independent installation or upgrade
passes required above. A source or packaged-document change restarts
qualification. If a shortened soak is requested, record the reason, risk,
independent evidence, and rollback plan on #1279 before publication.

## 6. Owner decision, unchanged tag, and publication

Before creating tag `v1.12.0`, complete all pre-tag gates on #1279: recheck the
release PR, independent review, CI, authoritative gate, candidate digests,
`rehearsal.json` verification, soak decision, adoption passes, and current PyPI
state; complete independent cross-vendor exact-candidate audits bound to
`$RELEASE_SHA` and `$CANDIDATE_RUN_ID`; re-verify release identity
(`python src/code_mower/release_identity.py --tag v1.12.0`) and unique
`resolve-run` candidate identity on `$RELEASE_SHA`; and record explicit
repository-owner approval on #1279 authorizing tagging and PyPI publication.

### Tag and publish unchanged bytes

Tag the release merge SHA and run no-publish verification first:

```bash
git fetch origin "$RELEASE_SHA"
test "$(gh pr view "$RELEASE_PR" --repo "$REPO" --json mergeCommit --jq '.mergeCommit.oid')" = "$RELEASE_SHA"
python src/code_mower/release_identity.py --tag v1.12.0
git tag -a v1.12.0 "$RELEASE_SHA" -m 'Code Mower v1.12.0'
git push origin refs/tags/v1.12.0
test "$(git rev-list -n 1 v1.12.0)" = "$RELEASE_SHA"
gh workflow run release.yml --repo "$REPO" --ref v1.12.0 \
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
    'import json, sys; run = json.loads(sys.argv[1]); pages = json.loads(sys.argv[2]); all_jobs = [j for p in pages for j in p.get("jobs", [])]; assert pages and pages[0].get("total_count") == len(all_jobs), (len(all_jobs), pages[:1]); jobs = {j["name"]: j["conclusion"] for j in all_jobs}; run_id, wf_id, sha, event, pypi = sys.argv[3:8]; assert run["id"] == int(run_id) and run["workflow_id"] == int(wf_id) and run["head_sha"] == sha and run["head_branch"] == "v1.12.0" and run["event"] == event and run["status"] == "completed" and run["conclusion"] == "success" and jobs.get("release-identity") == "success" and jobs.get("build-distributions") == "success" and jobs.get("verify-distributions") == "success" and jobs.get("publish-testpypi") == "skipped" and jobs.get("publish-pypi") == pypi, (run, jobs)' \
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
gh workflow run release.yml --repo "$REPO" --ref v1.12.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=true
```

Wait for that exact production publication run (`PUBLISH_RUN_ID`) to succeed
with `publish-pypi == "success"` and `publish-testpypi == "skipped"`, confirm
canonical PyPI serves the exact wheel and sdist SHA-256 digests recorded in
`candidate.json`, confirm `CODE_MOWER_TESTPYPI_PUBLISH` and
`CODE_MOWER_PYPI_PUBLISH` are explicitly `false`, re-verify `$CANDIDATE_DIR`
(`candidate.json` and `rehearsal.json`), confirm the remote `refs/tags/v1.12.0`
commit matches `$RELEASE_SHA`, and verify via paginated `gh api` plus
`scripts/release_candidate.py resolve-run` that a unique attempt-1 candidate
run exists for `$RELEASE_SHA` and matches `$CANDIDATE_RUN_ID` before creating
the GitHub Release:

```bash
PUBLISH_RUN_ID=REPLACE_WITH_PYPI_PUBLISH_RUN_ID
verify_release_run "$PUBLISH_RUN_ID" workflow_dispatch success
TAG_COMMIT_SHA="$(gh api "repos/$REPO/commits/refs/tags/v1.12.0" --jq .sha)"
test "$TAG_COMMIT_SHA" = "$RELEASE_SHA"
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
test "$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)" = "$CANDIDATE_RUN_ID"
```

Create the GitHub Release with the retained wheel and sdist plus immutable
`docs/v1120-release-notes.md`. Require the triggered `release`-event run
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
runner units, download `code-mower==1.12.0` from canonical PyPI without cache
or extra indexes. Verify artifact digests against `candidate.json`, installed
package `RECORD`/metadata integrity, `code-mower --version`, safe init
(including `--profile thin --dry-run` and `code-mower companion init --help`),
runner doctor, Board status, Graphify, and basic Slack. Run every Section 7
upgrade (`runners upgrade` and `self-update`) inside a scrubbed `env -i`
environment with pip config and caches disabled and canonical PyPI as the sole
index (`PIP_CONFIG_FILE=/dev/null`, `PIP_NO_CACHE_DIR=1`,
`PIP_INDEX_URL=https://pypi.org/simple/`, with no extra index, find-links,
`PIP_PYTHON`, or `PYTHONPATH` set), without mutating any active production
runner, and verify the canonical PyPI wheel digest against `candidate.json`
plus installed package `RECORD`/metadata integrity after each upgrade:

- **Explicit runner-venv upgrade:** seed a disposable runner venv with
  digest-verified `code-mower==1.11.2` (`previous_wheel_sha256` from
  `release.yml`), upgrade it via the reinstalled `1.12.0` CLI
  (`code-mower runners upgrade --venv-path <tmp-venv> --target 1.12.0 --json`)
  confirming `before_version == "1.11.2"` and `after_version == "1.12.0"`, and
  confirm clean `code-mower runners status --venv-path <tmp-venv> --json`
  (`healthy`, `venv_version == "1.12.0"`, `version_drift == false`,
  `issues == []`, `runners == []`).
- **Live automatic runner-venv upgrade via `self-update`:** in a separate
  disposable `HOME` containing a disposable pip-owned virtualenv `1.12.0` CLI
  (so `PIP_CONFIG_FILE=/dev/null` and `PIP_INDEX_URL=https://pypi.org/simple/`
  strictly govern the upgrade rather than `uv`'s system-level config) and a
  second disposable runner venv at `~/.local/share/code-mower/audit-runner-venv`
  seeded with digest-verified `code-mower==1.11.2`, run
  `code-mower self-update --version 1.12.0 --json` (without `--check` or
  `--skip-runner-venv`) under the same canonical-PyPI-only scrubbed pip
  environment; assert that `self-update` automatically discovers and upgrades
  the disposable runner venv from `1.11.2` to `1.12.0` (confirmed via
  `code-mower runners status --json` and by verifying installed package files
  and digests against the retained wheel in `candidate.json`), and confirm a
  subsequent pinned `code-mower self-update --version 1.12.0 --check --json`
  reports `current_version == "1.12.0"`, `target_version == "1.12.0"`, and
  `status == "up_to_date"`.

Record the release SHA, candidate, soak decision, adoption passes, publication
and release-event run IDs, artifact digests, and reinstall evidence on #1279
and the GitHub Release. Close #1279 only after the public package and release
evidence agree.
