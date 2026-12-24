# v3.1.0 qualification contract and evidence matrix

This immutable contract defines acceptance for #1467. Record observations on
the release PR, #1467 and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-3.1.0-py3-none-any.whl`, `code_mower-3.1.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v3.1.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==3.1.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v3.0.0 (#1464, `5595e4834bc645610baf453c5bd006cb0f15c9c5`) and these 11
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1465 | `a2edee3645d086ac5d88a1bb3fb732c111e3b033` | Enable Cloud Gate squash auto-merge in `.code-mower/policy.yml` |
| #1468 | `b82ea7efa48cfb2fd4349d793dbf65bd237b08ab` | Add control-plane worker drain endpoints and durable drain state |
| #1471 | `ef383e95a4f307765b40184333d90703778505ff` | Resolve v3.0.0 graduated P2 polish items (`app_create`, `doctor_fleet`, `render_release`) |
| #1470 | `403dac6bfbd60b6dd97b7ba8edd5f7155df050d6` | Simplify v2-first CLI surface and native `.code-mower/policy.yml` doctor support |
| #1469 | `8b124451f27813fc1d1077d4a411e8f5c536bae2` | Add opt-in `blocking.docs_only_severities` for docs-only PRs |
| #1466 | `a6da0d62efb2bbef2352ac50417be9f61ddad85a` | Fix deleted docs CI test ref and reconcile 13 active docs with v3.0.0 |
| #1475 | `ebe353186d95780242d319feed53707c2c71c6e7` | Add zero-drift CI test-ref and canonical doc CLI parser contract tests |
| #1476 | `6ba1d4df74995f4da049f4a3918e229fda61d64d` | Add rolling PR comment mirror for sanitized blocked findings |
| #1480 | `2b12613db17c7e91ce9cd441571aabc6fa0df751` | Enforce configured, validated override label in Cloud Gate size guardrail |
| #1479 | `6a88e8dc79281fc86075a6fac0277dead7400fc3` | Refuse symlinks when writing materialized context-pack output |
| #1481 | `ac916ab2b7076de44bceb7bbfbf1cac04de1bc69` | Percent-encode GitHub contents API path and ref in `local_llm` |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, package inventory, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 3.1.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v3.0.0 wheel (`458846d9bc75a4a5b3a21f4d477c24e384c3fec349a32bec15e698c62b901a90`, sdist `aa8ef6e7b8286c0e16ab0804fa5d1460e50b948bddb8232cb3a56f0290be3ac2`) to the retained wheel and rehearse disposable rollback. |
| Cloud Gate & CLI v3.1.0 features | Verify `POST /worker/drain` + `POST /worker/resume`, rolling PR comment mirror on blocked/pass verdicts, v2-first `code-mower --help` and native `.code-mower/policy.yml` `doctor`, `blocking.docs_only_severities` `git diff --raw -z` enforcement, and zero-drift CI/doc contract suites. |

Require a 24-hour soak and two independent installation or upgrade passes (or an
owner-approved shorter soak recorded with reason, risk, evidence, and rollback
plan on #1467 before publication). Follow the [v3.1.0 runbook](v310-release-runbook.md).
