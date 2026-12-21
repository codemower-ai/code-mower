# v2.3.0 qualification contract and evidence matrix

This immutable contract defines acceptance for #1420. Record observations on
the release PR, #1420 and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The reviewed release PR's actual `mergeCommit.oid` after independent review, CI and `code-mower/gate` pass on its exact head |
| Candidate | A unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-2.3.0-py3-none-any.whl`, `code_mower-2.3.0.tar.gz`, `candidate.json` and `rehearsal.json` |
| Publication | Annotated `v2.3.0` tag peeling to the same SHA, verified candidate run ID, no-publish run, production PyPI run and non-publishing release-event run |
| Installed release | `code-mower==2.3.0` downloaded from canonical PyPI, with digests matching the retained artifacts and GitHub assets |

## Source inventory

Require v2.2.0 (#1418, `4820e59f0f52025ab45f8cb1622d8156dcbed0a9`) and these 17
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1408 | `f9b62b1891ba812867f3de1dbbc6767805fe9b5e` | Add fail-closed docs-only pull request CI fast-path |
| #1422 | `0674b1643a9dc47b46f43684da904b420d93382b` | Sync core v2.2.0 operational and onboarding guides |
| #1421 | `35d8de2023594ecba54a11c2142952e45f5f5350` | Align supporting guides and release pointers with v2.2.0 |
| #1423 | `dadcb9adf02978a4557382cf89ede3dd5b90ca49` | Add headless macOS user launchd fallback in `worker_service.py` and `UV_NO_CACHE=1` + `--pip-args=--no-cache-dir` hygiene in `self_update.py` |
| #1424 | `2a500b54c832ba14557d8996fc015524a58eca4c` | Render sanitized structured Markdown findings and line annotations in blocked worker audit Check Runs (`output.text` + `output.annotations`) |
| #1427 | `dfd523eb82a500d97a929a40f623a507221e2cd8` | Add conditional multi-workflow CI discovery and fail-closed evaluation for P2 cap (closes #1284) |
| #1425 | `5a43a1d077b28d07bf4c024c9b0090b6357414fa` | Recognize pure zero-workflow `.code-mower/policy.yml` Cloud Gate repos in `doctor --fleet` and `fleet upgrade` |
| #1429 | `d48dbf27657ac4f288f27a7e407e07994667bcb1` | Support multi-installation GitHub App in Hosted Cloud Gate with per-installation isolation and App-JWT discovery |
| #1432 | `b10fc837a20c6b4b5ba9df1dcdd96ca2f32b3095` | Mint short-lived per-lease read-only clone tokens inside `POST /worker/claim` with absolute deadline enforcement |
| #1430 | `ca52c09ab21e5ca381f23268a613a1a87bbbe66f` | Add `code-mower worker pair` control-plane handshake CLI with optional Railway token sync and LaunchAgent guards |
| #1433 | `94f23cd7ff6658f7b6a1a44e3e4e447e5a920e9f` | Auto-read `.code-mower/policy.yml` via GitHub App API with SQLite caching and default-branch push invalidation |
| #1434 | `9ec291ea4c18a1d21ecf96cc9498c78633808a62` | Add opt-in `auto_merge` schema in `.code-mower/policy.yml` and multi-installation `CODE_MOWER_GITHUB_APP_INSTALLATION_IDS` in `doctor --container` |
| #1435 | `9082cc31fd1bbc865de8c33a45cac807f8a3253d` | Wire `--allow-worker-clone-tokens` / `CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS`, surface `/readyz` capability flags, and retire `POST /policy-sync` |
| #1436 | `c3d3505fa8ab8caf28d17fd890b6dc952e4f89bc` | Add opt-in Cloud Gate squash auto-merge for non-protected PRs with uncached single-repo token and trailer preservation |
| #1426 | `f6926c643e5d53f06d8e39d1967880311959e029` | Auto-retry once on transient GitHub comment-pagination drift in gate evaluation |
| #1428 | `9356988e85a13e7ef21a12fb320bdedfdd6e701a` | Harden Playwright setup in Board qualification and wire `calibration bench` CI + wheel rehearsal verification |
| #1437 | `291cb3d3364b9225ce76e554c26cf6d674d2d0aa` | Support opt-in `publication.include_structured_findings` in `.code-mower/policy.yml` compiled for worker Check Run findings |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source and installation | Privacy, docs, package inventory and Python 3.12 through 3.14 CI pass. A clean Python 3.12 installation prints `code-mower 2.3.0` and imports from the installed wheel. Extras remain opt-in. |
| Upgrade and rollback | Upgrade the canonical v2.2.0 wheel (`25f67a89acfbf5bdd2a950eb5575c27b771dfd1061d5f3991304481b2b9c967c`, sdist `9f5901bf93550684b07b153c3de8ecb7d059bce052ac8fd9d263d17e6cab5b47`) to the retained wheel and rehearse disposable rollback. |
| Multi-installation Cloud Gate, auto-read policy, and opt-in auto-merge | Verify `github_app/auth.py`, `github_app/client.py`, `github_app/reconciler.py`, `github_app/webhook.py`, `github_app/cli.py`, and `policy_spec.py`: multi-installation token/halt/rate-limit isolation and App-JWT repo installation discovery, automatic `.code-mower/policy.yml` reading with SQLite cache and default-branch push invalidation, `/readyz` capability flags, retirement of `POST /policy-sync` / `CODE_MOWER_POLICY_SYNC_TOKEN`, opt-in `auto_merge` schema (default off, squash-only, fail-closed) with uncached single-repo token (`contents: write`, `pull_requests: write`, `metadata: read`), protected-path refusal, no-retry merge PUT, `CODE_MOWER_BUILDER:<vendor>` trailer preservation, and `CODE_MOWER_GITHUB_APP_INSTALLATION_IDS` in `doctor --container`. |
| Worker clone tokens, `worker pair`, blocked Check Runs, and headless macOS hygiene | Verify `--allow-worker-clone-tokens` / `CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS` per-lease read-only clone token minting inside `POST /worker/claim` with absolute deadline enforcement, `code-mower worker pair` handshake with LaunchAgent ownership guards and smoke check, blocked `code-mower/audit/<lane>` Check Run `output.text` + `output.annotations` gated on default-branch `publication.include_structured_findings` (including `.code-mower/policy.yml` compilation in `policy_spec.py`), headless macOS LaunchAgent fallback (`LimitLoadToSessionType: ["Aqua", "Background"]`, `gui/<uid>` -> `user/<uid>`) in `worker_service.py`, and `UV_NO_CACHE=1` + `--pip-args=--no-cache-dir` in `self_update.py`. |
| Gate reliability, conditional P2 cap, fleet diagnostics, and CI hardening | Verify conditional multi-workflow CI discovery (`paths:`/`paths-ignore:`/`branches:`/`branches-ignore:`) in `p2_gate_bridge.py` and `init.py` (#1284), zero-workflow `.code-mower/policy.yml` Cloud Gate recognition in `doctor_fleet.py`, single-retry transient comment-pagination drift handling in `audit_labeler_lib.py`, fail-closed docs-only CI classification (`scripts/classify_ci_scope.py`), Playwright setup retries and offline `code-mower calibration bench` verification in CI and wheel rehearsal, `tests/lineage_consumer_fixtures.py`, and `scripts/release_candidate.py resolve-run`. Existing installations remain compatible with v2.2.0 workflows. |

Require a 24-hour soak and two independent clean installation or upgrade passes
(or an owner-approved shorter soak recorded with reason, risk, evidence and
rollback plan on #1420 before publication). Follow the
[v2.3.0 runbook](v230-release-runbook.md) and keep private state out of public
evidence.
