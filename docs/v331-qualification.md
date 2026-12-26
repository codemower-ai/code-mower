# v3.3.1 qualification contract and evidence matrix

This immutable contract defines acceptance for #1569. Record observations on
the release PR, #1569 and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-3.3.1-py3-none-any.whl`, `code_mower-3.3.1.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v3.3.1` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==3.3.1` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v3.3.0 (#1545, `17ec70cf7b33e886bf41657ccf50ea279beba54e`) and these 6
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1563 | `45914500d44f8be9411fdda8debe52d8589f233e` | Record live v3.3.0 posture and publish v3.4.0 roadmap |
| #1565 | `2bab740d639b2c56104caf2b89fce5ecb16ebf37` | Align CLI surface and fleet docs with v3.3.0 |
| #1564 | `4c2920ea53652398a2582a6ab3851758cc7ce9d3` | Run macOS SSH Antigravity smoke probe inside `gui/<uid>` launchd domain |
| #1567 | `3133364f56bc5de285dd0584e608b3a6771e33cf` | Remove obsolete v1/v2 `init` flags and stale `v2.3.0` references from active docs |
| #1566 | `5551defeef64c882d425cd03c68ffdea50d8f26e` | Fix stale `init` and `doctor` CLI hints in `next_steps.py` and `migration.py` |
| #1570 | `0a950852b596a544b92bc656461974055c1c906e` | Enable `docs_only_severities: [P0, P1]`, `effort: auto`, and `p2_round_limit: 4` in `.code-mower/policy.yml` |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, package inventory, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 3.3.1`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v3.3.0 wheel (`954d002b593e19d230594ed7b9da2cd0a947f199c36c22302546a588e49b08d4`, sdist `629752016e82148dc9f32ecb5d2d8028408e11c62f65e6a1b5d3833d9a57ac06`) to the retained wheel and rehearse disposable rollback. |
| Patch features | Verify macOS SSH `gui/<uid>` Antigravity worker smoke probe (`tests/test_worker_service.py` and retained-candidate smoke rehearsal), zero-obsolete-flag CLI hints in `next_steps.py` and `migration.py`, and post-publication `code-mower doctor --fleet` (without `--skip-smoke`) passing across configured worker lanes (`0` failures). |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on #1569 before publication).
Follow the [v3.3.1 runbook](v331-release-runbook.md).
