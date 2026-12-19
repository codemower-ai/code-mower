# v2.1.0 qualification contract and evidence matrix

This immutable contract defines acceptance for #1384. Record observations on
the release PR, #1384 and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The reviewed release PR's actual `mergeCommit.oid` after independent review, CI and `code-mower/gate` pass on its exact head |
| Candidate | A unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-2.1.0-py3-none-any.whl`, `code_mower-2.1.0.tar.gz`, `candidate.json` and `rehearsal.json` |
| Publication | Annotated `v2.1.0` tag peeling to the same SHA, verified candidate run ID, no-publish run, production PyPI run and non-publishing release-event run |
| Installed release | `code-mower==2.1.0` downloaded from canonical PyPI, with digests matching the retained artifacts and GitHub assets |

## Source inventory

Require v2.0.0 (#1382, `aaafa18344219938850a539f5698a415b860a22c`) and these 15
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1385 | `61749ae4235a99a0b3fe266bea2a2d021605d8f4` | Record published v2.0.0 baseline and v2.1.0 Epic #1384 roadmap |
| #1387 | `e313cad7e0d27dc54d50ae58f2f79a921de2aea2` | Expand seeded benchmark corpus with 24 P0/P1 regression cases |
| #1390 | `bb9c11fe6ebdde9fd1e3e8024f4b3d4a0d5772f7` | Add v2 `active_pr_ops` projection parity and `policy sync-cloud` CLI |
| #1389 | `796b899eaa12f141797193e2185acce979bc9fb0` | Add `runners sync-env` and sanitized `claude_oauth_expires_at` status |
| #1388 | `81a1a72ba0199c8e2fae17b220231ac833d6bba2` | Add App permission checks, Claude OAuth expiry check, and linear JS facts parser |
| #1392 | `73a669773b0042fe3b27ec276bd2b93207696d2c` | Complete 51-case benchmark corpus and `Fraction`-based P0/P1 parity gate |
| #1393 | `5d60857ba504a0db4bacd615bd411c56e7a1f4e5` | Default bare `code-mower init` to v2 `policy.yml` with `--legacy-v1` fallback |
| #1391 | `dac01f42492718d1ede53e208b3ba10668cc9769` | Add bounded transient infra retry for local CLI audit runners |
| #1396 | `f4d980010329ba263e4c5ab2edd2354e4fd9932e` | Calibrate reviewer recall parity and anti-ratchet rubric |
| #1395 | `7cd2cba3cc7b56672d2709c3d3b333efb3c107ea` | Auto-bump standalone pin and sync `builder:antigravity` in `fleet upgrade` |
| #1394 | `f9295cbfcd554799736442fbf75e5380f7568076` | Add transition-only daily `code-mower fleet heartbeat` |
| #1397 | `d7d2f380d96dbdada8038bfed2d557d50339bcc4` | Add `--keep-local-cli-audits` to `code-mower upgrade --to-zero-workflow` |
| #1400 | `b5ec23b6a100355f395f5f4c361a1e9916b27071` | Require `pull_requests: write` alongside `issues: write` in `active_pr_ops` |
| #1399 | `7b732b6e1c82a1dadf6571415c596d6662254c0e` | Wire attested local-CLI execution and publication for `antigravity_cli` |
| #1401 | `97f41a099a8385b947eff63bff15b0753a499616` | Promote `antigravity_cli` to calibrated opt-in `merge_authority: true` 3rd peer lane |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source and installation | Privacy, docs, package inventory and Python 3.12 through 3.14 CI pass. A clean Python 3.12 installation prints `code-mower 2.1.0` and imports from the installed wheel. Extras remain opt-in. |
| Upgrade and rollback | Upgrade the canonical v2.0.0 wheel (`3e69a0243b22afdcf1330b32e33b8b8282809c49de80689a5547dee852acf36c`, sdist `ea716fe4458b18c431ca10268215ac048dc2c4308b259a2ac3814aadbb99412e`) to the retained wheel and rehearse disposable rollback. |
| Cloud Gate and hybrid zero-workflow | Verify `PROFILE_ACTIVE_PR_OPS` requires `pull_requests: write` + `issues: write` while forbidding `contents`/`workflows`/`administration`, `doctor --fleet` checks App permissions and `CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT`, and `upgrade --to-zero-workflow --keep-local-cli-audits` retains local-CLI audit workflows. |
| Calibration and 3rd peer lane | Verify the 51-case corpus (`seeded_corpus_p0p1.py`, `seeded_corpus_controls.py`), `calibration_parity_passed()`, attested `antigravity_cli_audit_pr.py` publication, `"antigravity-reviewer-v210"` in `role_eligibility.py`, and fail-closed `provider_capabilities.py` normalization. |
| Onboarding and fleet plumbing | Verify bare `init` v2 default (`--legacy-v1` fallback), `policy_sync.py` (`policy sync-cloud`), `runners sync-env`, `audit_retry.py` (`CODE_MOWER_AUDIT_INFRA_RETRIES`), `fleet_heartbeat.py`, standalone pin sync, `tests/lineage_consumer_fixtures.py`, and `scripts/release_candidate.py resolve-run`. Existing installations remain compatible with v2.0.0 workflows. |

Require a 24-hour soak and two independent clean installation or upgrade passes
(or an owner-approved shorter soak recorded with reason, risk, evidence and
rollback plan on #1384 before publication). Follow the
[v2.1.0 runbook](v210-release-runbook.md) and keep private state out of public
evidence.
