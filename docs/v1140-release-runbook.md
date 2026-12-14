# v1.14.0 immutable candidate and publication runbook

The release PR performs no tag or package publication. Qualification consumes
the exact retained candidate built from its merge SHA. Index commands select
`code-mower==1.14.0` only after publication. (`v1.13` is intentionally skipped.)

## 0. Prove the release entry gates

The v1.6.x, v1.7.0, v1.8.0, v1.9.0, v1.10.0, v1.11.0, v1.11.1, v1.11.2, and
v1.12.0 entry gates remain closed: Board clarity #1063, audit-history
hardening #1104, hosted capability tracking #978, v1.7.0 release #1194, v1.8.0
release #1218, v1.9.0 release #1241, v1.10.0 release #1248, v1.11.0 release
#1261, v1.11.1 release #1263, v1.11.2 release #1266, and v1.12.0 release #1279
are complete. Recheck the hosted production capability before candidate
dispatch. Require the exact accepted contract identity already qualified for
v1.6.0. A stale response, `accepting: false`, or a changed schema, version, or
digest reopens the gate.

Confirm v1.12.0 (#1286, `3db67b2a7c700e3cae3d0cbeb836ad46205cba62`), #1285
(`2dce16484a138c8bab99d04441961184f6565647`), #1287
(`9c696351124c518154c06f8aca874572543c55ed`), #1292
(`2d9a1ffb95bb5d15cb0138ba9760ec4d7276665c`), #1294
(`d1e7404df5711e7f719ceb54f9e5e6670caa2214`, Ref #1291, Closes #1247), #1293
(`b42a77ff98455d04dfaaa4366376c3d1e90c050c`, Ref #1288), #1295
(`800cd4662ff470e56d25137c138beda31107cd4a`, Ref #1288, #1284), #1298
(`bc93de55b1b47c243dac798b6c945e877371240a`), #1297
(`a16cc8b5057aaf50cd860a307e1bdff259348d72`, Ref #1288), #1302
(`b7b021260060454b4b1b24be9a0aa05c7350f31c`), #1296
(`4ae1b70473eebe220987f27a26e1bb4ca1a7d171`, Closes #1290), #1303
(`0502213731825a55445b94f9aa98a0e4fbb1131c`, Closes #1291, Ref #1288), and
#1304 (`fbc0235753cf9de0bc55c896dd2a35a6e079284f`, Ref #1288) are ancestors of
the prospective release head.

## 1. Review and merge the release PR

Require one writer, an independent exact-head audit with no P0, P1, or P2
findings, full Python 3.12 through 3.14 CI (triggered automatically on
`release/*`), documentation lifecycle and rendering checks, package projection
and wheel rehearsal, release-integrity checks, and the authoritative gate.
Confirm v1.12.0 (#1286, `3db67b2a`), #1285 (`2dce1648`), #1287 (`9c696351`),
#1292 (`2d9a1ffb`), #1294 (`d1e7404d`), #1293 (`b42a77ff`), #1295 (`800cd466`),
#1298 (`bc93de55`), #1297 (`a16cc8b5`), #1302 (`b7b02126`), #1296 (`4ae1b704`),
#1303 (`05022137`), and #1304 (`fbc02357`) are ancestors, then bind the merged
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

Wait for that dispatched `release-candidate.yml` attempt-1 run on `$RELEASE_SHA`
to reach `status == "completed"` and `conclusion == "success"` before resolving
it (for example via `gh run list --workflow release-candidate.yml --repo "$REPO" --commit "$RELEASE_SHA"`
and `gh run watch <run-id> --repo "$REPO" --exit-status`).

Create a clean detached worktree at `$RELEASE_SHA` so local release tooling
matches `v1.14.0`, prepare a local Python 3.12 virtualenv with the release
verifier dependencies (`PyYAML>=6.0` and `packaging>=23.2`), resolve the
unique attempt-1 candidate run via paginated `gh api` plus
`scripts/release_candidate.py resolve-run`, download the retained candidate,
and verify both `candidate.json` and `rehearsal.json` (per
[PyPI Release Runbook](pypi-release.md)):

```bash
WORKTREE_DIR="$(mktemp -d)/v1140-release"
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
CANDIDATE_DIR="$PWD/v1140-candidate-$CANDIDATE_RUN_ID"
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
- an upgrade from v1.12.0 with state preservation and disposable rollback;
- the checkout-free remote observer and safe init paths (including
  `code-mower init --profile thin --dry-run`,
  `code-mower companion init --help`, and
  `code-mower agent sync-rules --help`);
- offline installed-wheel verification in a clean temporary Python 3.12 venv
  under a scrubbed `env -i` environment with `PYTHONPATH` unset: first verify
  the retained `code_mower-1.14.0-py3-none-any.whl` SHA-256 against
  `candidate.json`, install only the retained wheel and its runtime
  dependencies offline from a pre-staged local wheelhouse (with any
  `code_mower-*.whl` removed from the wheelhouse), and complete the
  base-install check (`code-mower --version` prints `code-mower 1.14.0`,
  `code_mower.__file__` resolves from the venv `site-packages` outside the
  checkout, and `code-mower self-update --help` / `runners --help` /
  `agent sync-rules --help` / `upgrade --help` / `init --help` succeed with no
  test or optional extras installed); then, separately after the base-install
  check, install pre-staged `pytest` and its dependency wheels offline from the
  local wheelhouse (`--no-index --find-links`) into that rehearsal venv and run
  `git archive "$RELEASE_SHA"`-extracted `tests/test_self_update.py`,
  `tests/test_runners.py`, `tests/test_preflight.py`,
  `tests/test_codex_audit_pr.py`, and `tests/test_claude_audit_pr.py`
  (extracting shared helper `tests/lineage_consumer_fixtures.py` alongside
  them) via `python -P -m pytest` (reserving live PyPI `self-update` and
  `runners upgrade` checks for post-publication Section 7, since
  pre-publication PyPI still serves `1.12.0`);
- reusable PR-ops (`pr_ops.py` + `code-mower-pr-ops-caller.yml.j2`),
  `code-mower upgrade --to-thin-reusable` (writing `code-mower-gate.yml` and
  `code-mower-pr-ops.yml`, removing unmodified `code-mower-agent-pr-labeler.yml`
  and `local-audit-request.yml`, plus `local-cli-audit.yml` and
  `local-audit-publication.yml` only on zero-`local_cli` repos, along with
  unreferenced verified `tools/` mirrors, while retaining uncovered automated
  workflows, `local_cli` audit workflows on `local_cli` repos, and custom
  workflows), `code-mower agent sync-rules` with `~/.grok/` support and
  headless audit-runner guards, and curated CLI front-door commands (#1297 at
  `a16cc8b5`, #1304 at `fbc02357`, #1296 at `4ae1b704`, #1292 at `2d9a1ffb`)
  via exact-`$RELEASE_SHA` `tests/test_pr_ops.py`,
  `tests/test_upgrade_thin_reusable.py`, `tests/test_agent_sync_rules.py`, and
  `tests/test_release_hygiene.py`, PLUS:
  1. an unmocked `--to-thin-reusable` cutover rehearsal using the installed
     retained wheel (`code-mower upgrade --to-thin-reusable --reusable-ref "$RELEASE_SHA"`
     dry-run, `--apply`, and `--check`) on both a disposable zero-`local_cli`
     repo and a disposable `local_cli` repo confirming caller rendering,
     `validation.actionlint == "passed"` (with `actionlint` installed and
     without `--no-actionlint`), exact removed/retained workflow sets, and
     positive live upstream GitHub `workflow_call` input/secret/permission
     contract verification against `codemower-ai/code-mower` at `$RELEASE_SHA`
     (with authenticated `gh` and zero upstream-verification warnings); and
  2. live GitHub Actions execution against `$RELEASE_SHA` using disposable
     sandbox repos with GitHub Actions enabled and `DISPATCH_TOKEN` or
     `CODE_MOWER_APP_ID` / `CODE_MOWER_APP_PRIVATE_KEY` secrets configured:
     (a) on a migrated `local_cli` sandbox whose default branch holds the exact
     unmodified output of `code-mower upgrade --to-thin-reusable --reusable-ref "$RELEASE_SHA" --apply`,
     with `CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED=true` and the self-hosted
     audit runner environment setting `CODE_MOWER_STANDALONE_COMMAND` to the
     retained `1.14.0` candidate wheel venv's `bin/code-mower` (verified
     against `candidate.json`), open a same-repo canary PR with a builder
     branch prefix or `CODE_MOWER_BUILDER:<vendor>` trailer and verify
     `code-mower-pr-ops-reusable.yml@$RELEASE_SHA` applies `builder:<vendor>`
     and `needs-<lane>-audit` and dispatches `code-mower-local-review`,
     `local-cli-audit.yml` runs the `1.14.0` candidate wheel and publishes the
     attested verdict via `local-audit-publication.yml`, and
     `code-mower-gate-reusable.yml@$RELEASE_SHA` publishes a blocking
     `code-mower/gate` commit status before peer audits finish and transitions
     `code-mower/gate` to `success` on that exact head SHA once the required
     attested peer audit(s) pass; and (b) on a minimal two-caller sandbox
     (`code-mower-gate.yml` + `code-mower-pr-ops.yml` only, without legacy
     `*-clear-stale.yml`), remove `needs-<lane>-audit` and seed a
     `<lane>-audit-done` / `<lane>-audit-blocked` label for an eligible
     non-author peer lane (a vendor different from the PR builder) on a
     same-repo canary PR, push a new commit to trigger `synchronize`, and
     verify `code-mower-pr-ops-reusable.yml@$RELEASE_SHA` clears that peer
     lane's stale label and restores `needs-<lane>-audit` (confirmed in
     `pr_ops --json`);
- unified Cursor -> Grok Build vendor-family author exclusion
  (`vendor_families.py`), Hosted Cloud Gate `/livez` boot resilience, per-repo
  `shadow`/`active` single-writer modes, `code-mower/gate-shadow`,
  housekeeping check filtering, `gate:override` parity, `gate.publisher`
  deferral, `decisions.extract_audit_findings()` JSON waiver parsing, `doctor`
  dual-writer detection, P2 cap CI discovery, serialized graduation, and
  `audit.protected_paths` Round-6 owner check-in (#1294 at `d1e7404d`, #1293
  at `b42a77ff`, #1295 at `800cd466`, #1303 at `05022137`) via
  exact-`$RELEASE_SHA` `tests/test_builder_lineage.py`,
  `tests/test_github_app.py`, `tests/test_decisions.py`, `tests/test_doctor.py`,
  `tests/test_p2_cap.py`, `tests/test_p2_gate_wiring.py`,
  `tests/test_agent_rules.py`, and `tests/test_init_build_loop.py`;
- Claude sanitized read-only snapshot delta rounds, Antigravity `--effort` /
  `--delta-context-file` hooks, and Mac Studio non-blocking Antigravity shadow
  audit workflow (#1298 at `bc93de55`, #1285 at `2dce1648`, #1287 at
  `9c696351`) via exact-`$RELEASE_SHA` `tests/test_claude_audit_pr.py`,
  `tests/test_antigravity_cli_audit_pr.py`, `tests/test_delta_live_wiring.py`,
  `tests/test_preflight.py`, and `tests/test_antigravity_shadow_workflow.py`;
- regression coverage for `v1.12.0` / `v1.11.x` single-owner workflow
  separation, delta fix-round audits, companion-bot scaffolding, and
  reverse-paginated GraphQL `timelineItems` `gate:override` verification via
  exact-`$RELEASE_SHA` `tests/test_delta_envelope.py`,
  `tests/test_delta_prompt.py`, `tests/test_companion_init.py`,
  `tests/test_companion_bots.py`, `tests/test_gate_timeline_graphql.py`, and
  `tests/test_lineage_producer_artifacts.py`;
- Board, Graphify, GitHub App gate, basic Slack lifecycle, metadata-only
  privacy, and capability-gated lifecycle-summary regression checks; and
- two independent installation or upgrade passes in clean environments.

## 4. Run one bounded private Slack telemetry canary

Revalidate the accepted v1.6.0 bounded private Slack telemetry canary and local
versus hosted reconciliation. Because v1.14.0 does not expand the Slack,
privacy, cloud, or hosted service-contract boundaries, do not create paid
provider work unless comparison with v1.12.0 finds an unexpected provider,
privacy, cloud, or service-contract change. If new provider work becomes
necessary, obtain a numeric task and aggregate campaign ACU cap first, and
record provider exit, authorized usage, and settled usage as separate facts.
Record only public identifiers and sanitized outcomes.

## 5. Soak and independent adoption

Keep candidate bytes unchanged for at least 24 hours after the immutable
candidate is built and available (and after the final source change). During
the interval, obtain the two independent installation or upgrade passes required above. A source or packaged-document change restarts
qualification. If a shortened soak is requested, record the reason, risk,
independent evidence, and rollback plan on #1306 before publication.

## 6. Owner decision, unchanged tag, and publication

Before creating tag `v1.14.0`, complete all pre-tag gates on #1306: recheck the
release PR, independent review, CI, authoritative gate, candidate digests,
`rehearsal.json` verification, soak decision, adoption passes, and current PyPI
state; complete independent cross-vendor exact-candidate audits bound to
`$RELEASE_SHA` and `$CANDIDATE_RUN_ID`; re-verify release identity
(`.venv/bin/python src/code_mower/release_identity.py --tag v1.14.0`) and unique
`resolve-run` candidate identity on `$RELEASE_SHA`; and record explicit
repository-owner approval on #1306 authorizing tagging and PyPI publication.

### Tag and publish unchanged bytes

Tag the release merge SHA and run no-publish verification first:

```bash
git fetch origin "$RELEASE_SHA"
test "$(gh pr view "$RELEASE_PR" --repo "$REPO" --json mergeCommit --jq '.mergeCommit.oid')" = "$RELEASE_SHA"
.venv/bin/python src/code_mower/release_identity.py --tag v1.14.0
git tag -a v1.14.0 "$RELEASE_SHA" -m 'Code Mower v1.14.0'
git push origin refs/tags/v1.14.0
test "$(git rev-list -n 1 v1.14.0)" = "$RELEASE_SHA"
gh workflow run release.yml --repo "$REPO" --ref v1.14.0 \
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
  local run_id="$1" expected_event="$2" expected_pypi="$3" run_json jobs_json dist_tmp rc=0
  gh run watch "$run_id" --repo "$REPO" --exit-status
  run_json="$(gh api "repos/$REPO/actions/runs/$run_id")"
  jobs_json="$(gh api --paginate --slurp "repos/$REPO/actions/runs/$run_id/jobs?per_page=100")"
  dist_tmp="$(mktemp -d)"
  (
    gh run download "$run_id" --repo "$REPO" --name code-mower-dist --dir "$dist_tmp"
    env -i PATH="/usr/bin:/bin" "$PY312" -I -c \
      'import hashlib, json, pathlib, sys; run = json.loads(sys.argv[1]); pages = json.loads(sys.argv[2]); all_jobs = [j for p in pages for j in p.get("jobs", [])]; assert pages and pages[0].get("total_count") == len(all_jobs), (len(all_jobs), pages[:1]); jobs = {j["name"]: j["conclusion"] for j in all_jobs}; run_id, wf_id, sha, event, pypi, cand_dir, dist_dir = sys.argv[3:10]; assert run["id"] == int(run_id) and run["workflow_id"] == int(wf_id) and run["run_attempt"] == 1 and run["head_sha"] == sha and run["head_branch"] == "v1.14.0" and run["event"] == event and run["status"] == "completed" and run["conclusion"] == "success" and jobs.get("release-identity") == "success" and jobs.get("build-distributions") == "success" and jobs.get("verify-distributions") == "success" and jobs.get("publish-testpypi") == "skipped" and jobs.get("publish-pypi") == pypi, (run, jobs); cand = json.loads((pathlib.Path(cand_dir) / "candidate.json").read_text(encoding="utf-8")); expected = cand["artifacts"]; dist_root = pathlib.Path(dist_dir); actual = {p.relative_to(dist_root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in dist_root.rglob("*") if p.is_file()}; assert actual == expected, (actual, expected)' \
      "$run_json" "$jobs_json" "$run_id" "$RELEASE_WORKFLOW_ID" "$RELEASE_SHA" "$expected_event" "$expected_pypi" "$CANDIDATE_DIR" "$dist_tmp"
  ) || rc=$?
  rm -rf -- "$dist_tmp"
  return "$rc"
}
```

Wait for that exact no-publish verification run (`VERIFY_RUN_ID`) to succeed
with both publish jobs skipped and `code-mower-dist` matching `candidate.json`
byte-for-byte, confirm tag, SHA, candidate identity, digests, inventories, and
rehearsal, and re-verify `resolve-run` uniqueness before publishing the same
candidate:

```bash
VERIFY_RUN_ID=REPLACE_WITH_NO_PUBLISH_VERIFY_RUN_ID
verify_release_run "$VERIFY_RUN_ID" workflow_dispatch skipped
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
test "$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | .venv/bin/python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)" = "$CANDIDATE_RUN_ID"
gh workflow run release.yml --repo "$REPO" --ref v1.14.0 \
  -f expected_sha="$RELEASE_SHA" -f candidate_run_id="$CANDIDATE_RUN_ID" \
  -f publish_testpypi=false -f publish_pypi=true
```

Wait for that exact production publication run (`PUBLISH_RUN_ID`) to succeed
with `publish-pypi == "success"` and `publish-testpypi == "skipped"`, confirm
canonical PyPI serves the exact wheel and sdist SHA-256 digests recorded in
`candidate.json`, confirm `CODE_MOWER_TESTPYPI_PUBLISH` and
`CODE_MOWER_PYPI_PUBLISH` are explicitly `false`, re-verify `$CANDIDATE_DIR`
(`candidate.json` and `rehearsal.json`), confirm the remote `refs/tags/v1.14.0`
commit matches `$RELEASE_SHA`, and verify via paginated `gh api` plus
`scripts/release_candidate.py resolve-run` that a unique attempt-1 candidate
run exists for `$RELEASE_SHA` and matches `$CANDIDATE_RUN_ID` before creating
the GitHub Release:

```bash
PUBLISH_RUN_ID=REPLACE_WITH_PYPI_PUBLISH_RUN_ID
verify_release_run "$PUBLISH_RUN_ID" workflow_dispatch success
TAG_COMMIT_SHA="$(gh api "repos/$REPO/commits/refs/tags/v1.14.0" --jq .sha)"
test "$TAG_COMMIT_SHA" = "$RELEASE_SHA"
CANDIDATE_RUNS_JSON="$(gh api --paginate --slurp \
  "repos/$REPO/actions/workflows/release-candidate.yml/runs?head_sha=$RELEASE_SHA&event=workflow_dispatch&branch=main&status=success&per_page=100")"
test "$(printf '%s\n' "$CANDIDATE_RUNS_JSON" \
  | .venv/bin/python scripts/release_candidate.py resolve-run --runs - \
    --source-sha "$RELEASE_SHA" --repo "$REPO" --id-only)" = "$CANDIDATE_RUN_ID"
```

Create the GitHub Release with the retained wheel and sdist plus immutable
`docs/v1140-release-notes.md`. Require the triggered `release`-event run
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
runner units, download `code-mower==1.14.0` from canonical PyPI without cache
or extra indexes. Verify artifact digests against `candidate.json`, installed
package `RECORD`/metadata integrity, `code-mower --version`, safe init
(including `--profile thin --dry-run`, `code-mower companion init --help`, and
`code-mower agent sync-rules --help`), runner doctor, Board status, Graphify,
and basic Slack. Run every Section 7 upgrade (`runners upgrade` and
`self-update`) inside a scrubbed `env -i` environment with pip config and
caches disabled and canonical PyPI as the sole index
(`PIP_CONFIG_FILE=/dev/null`, `PIP_NO_CACHE_DIR=1`,
`PIP_INDEX_URL=https://pypi.org/simple/`, with no extra index, find-links,
`PIP_PYTHON`, or `PYTHONPATH` set), without mutating any active production
runner, and verify the canonical PyPI wheel digest against `candidate.json`
plus installed package `RECORD`/metadata integrity after each upgrade:

- **Explicit runner-venv upgrade:** seed a disposable runner venv with
  digest-verified `code-mower==1.12.0` (`previous_wheel_sha256` from
  `release.yml`), upgrade it via the reinstalled `1.14.0` CLI
  (`code-mower runners upgrade --venv-path <tmp-venv> --target 1.14.0 --json`)
  confirming `before_version == "1.12.0"` and `after_version == "1.14.0"`,
  verify the upgraded runner venv's installed package files and SHA-256 digests
  against the retained wheel in `candidate.json`, and confirm clean
  `code-mower runners status --venv-path <tmp-venv> --json` (`healthy`,
  `venv_version == "1.14.0"`, `version_drift == false`, `issues == []`,
  `runners == []`).
- **Live thin-reusable workflow cutover and execution against tag `v1.14.0`:**
  using the reinstalled canonical `1.14.0` CLI on a disposable copied-workflow
  repo, run `code-mower upgrade --to-thin-reusable --reusable-ref v1.14.0`
  (dry-run, `--apply`, and `--check`) without mocking upstream verification to
  confirm live tag `v1.14.0` passes full `workflow_call` contract validation
  against `codemower-ai/code-mower/.github/workflows/code-mower-pr-ops-reusable.yml@v1.14.0`
  and `code-mower-gate-reusable.yml@v1.14.0`, and repeat the two Section 3
  live sandbox PR checks pinned to `@v1.14.0` (with
  `CODE_MOWER_STANDALONE_COMMAND` pointing to the canonical PyPI `1.14.0`
  venv's `bin/code-mower`): confirming on the migrated `local_cli` sandbox
  that `code-mower-pr-ops-reusable.yml@v1.14.0` labels and dispatches
  `code-mower-local-review`, `local-cli-audit.yml` runs canonical `1.14.0`,
  and `code-mower-gate-reusable.yml@v1.14.0` transitions `code-mower/gate`
  commit status from blocking to `success` on that exact head SHA after
  attested peer audits pass, and confirming on the minimal two-caller sandbox
  (without legacy `*-clear-stale.yml`) that after removing `needs-<lane>-audit`
  and seeding a stale `<lane>-audit-done` / `<lane>-audit-blocked` label for an
  eligible non-author peer lane, `code-mower-pr-ops-reusable.yml@v1.14.0`
  clears the stale label and restores `needs-<lane>-audit` on `synchronize`.
- **Live automatic runner-venv upgrade via `self-update`:** in a separate
  disposable `HOME` containing a disposable pip-owned virtualenv `1.14.0` CLI
  (so `PIP_CONFIG_FILE=/dev/null` and `PIP_INDEX_URL=https://pypi.org/simple/`
  strictly govern the upgrade rather than `uv`'s system-level config) and a
  second disposable runner venv at `~/.local/share/code-mower/audit-runner-venv`
  seeded with digest-verified `code-mower==1.12.0`, run
  `code-mower self-update --version 1.14.0 --json` (without `--check` or
  `--skip-runner-venv`) under the same canonical-PyPI-only scrubbed pip
  environment; assert that `self-update` automatically discovers and upgrades
  the disposable runner venv from `1.12.0` to `1.14.0` (confirmed via
  `code-mower runners status --json` and by verifying installed package files
  and digests against the retained wheel in `candidate.json`), and confirm a
  subsequent pinned `code-mower self-update --version 1.14.0 --check --json`
  reports `current_version == "1.14.0"`, `target_version == "1.14.0"`, and
  `status == "up_to_date"`.

Record the release SHA, candidate, soak decision, adoption passes, publication
and release-event run IDs, artifact digests, and reinstall evidence on #1306
and the GitHub Release. Close #1306 only after the public package and release
evidence agree.
