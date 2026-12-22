# v3.0.0 qualification contract and evidence matrix

This immutable contract defines acceptance for #1441. Record observations on
the release PR, #1441 and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-3.0.0-py3-none-any.whl`, `code_mower-3.0.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v3.0.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==3.0.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v2.3.0 (#1438, `aea8b50ba927c4b745de4bbc84c778c7231fae54`) and these 20
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1439 | `ec4e1de0d26b64bd407a1a103b0ef83e21867516` | Align current state and roadmap with published v2.3.0 |
| #1440 | `3043a7a8231df5952e472662164deef6f5157516` | Align supporting guides and command surface with v2.3.0 |
| #1444 | `88b7851d7bfec25af6b70606033a484cf0055f23` | Add Check Run waiver/P2 parity, sanitized fix hints, and solo/team structured findings default |
| #1442 | `6a7ed6d56a2609243611f441315133f93813bb9b` | Add 1-click `app create` wizard and first-time `worker pair` bootstrap |
| #1445 | `b7db3685bfdac05780442f468555a66befd57cd4` | Support native `.code-mower/policy.yml` in preflight and clean `doctor --fleet` hybrid detection |
| #1447 | `0c1857b7e485cc8eb57fc009e41315c8d3e3f820` | Decouple 14 test modules from checked-in `code-mower.yml` and legacy workflows |
| #1449 | `68de43fd3153a158f507cddd2ab3026d2915f251` | Decouple remaining 5 test modules from checked-in legacy config and workflows |
| #1450 | `d78254d2a1a905a8814071c61786006bee6100a9` | Parallelize `test_branch_policy` (7.1x) and `test_devin_builder_lane` (5.8x) |
| #1448 | `20672947f95a07410a31c89d693395c78c9380ae` | Retire `POST /policy-sync`, `REPO_POLICIES_JSON`, and `sync-cloud` |
| #1452 | `8e7595a6fab03b7b638de53eea84232c21b07a54` | Delete retired `policy_sync` module and manifest entries |
| #1453 | `2209be12fd3d2bd03eb03d78f922ab67b787edf4` | Delete legacy `migration_mirror` module |
| #1451 | `8e2ccc0a3cd2ab40d9b4e906cfdef08b0cf99072` | Decouple release hygiene, policy spec, and shadow helper from legacy files |
| #1455 | `c27e901d831ab7bd81469a456d39c785a8a1c0aa` | Add CI scope classifier outputs (`--all-outputs`) and `--exclude-prefix` test filtering |
| #1456 | `38a73cd79ad250976beb81a40bd60e989da58943` | Accept behind-main ancestor PR base SHA and read trusted policy from base tip in worker |
| #1457 | `5843a7ba6b1da4ab145c0fe65220f2080b56fad5` | Allow solo-founder org `preset: solo` overrides and decisions in Cloud Gate |
| #1454 | `e228660b8671933ed54be6c555e238f1b6a0f2b3` | Auto-file P2 graduation follow-up issue in Cloud Gate `active_pr_ops` |
| #1460 | `ce4790a0bb356deed680430b48880eecab6f9a4a` | Add active-doc machine-pin version drift guard and worker control-plane status check |
| #1459 | `93a57488ac8cb6e4d10c9df3131762a7cb120a29` | Delete legacy v1 Actions audit modules, templates, wrappers, and dead tests |
| #1462 | `b3ed9c81b7a5693e254a5a0422ee1c7e567c5403` | Migrate repo to `.code-mower/policy.yml` (`preset: solo`), delete 14 legacy workflows, wire path-scoped fast CI |
| #1463 | `49bc852f1f64b5526cc14d7ad81f02225e52abf0` | Parameterize current-release tests via `release_metadata` with fail-closed inventory parser |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, package inventory, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 3.0.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v2.3.0 wheel (`c52e63fa58fc7bf2b110cf3131022cbfb1f95bd4b05b3d1903a3228bbdd9b468`, sdist `51eb412847e0477c9e70f05362d40042c01cb180951bd80ec05a9c2c047a6d32`) to the retained wheel and rehearse disposable rollback. |
| Pure Cloud Gate & breaking removals | Verify `app_create.py`, Check Run waiver/P2 parity, native `.code-mower/policy.yml` in `preflight`/`doctor --fleet`, behind-main ancestor base-SHA handling, solo-founder org overrides, auto-filed P2 follow-up issues, active-doc drift guard, and absence of deleted v1 Actions/`policy_sync`/`migration_mirror` modules. Distinguish installed-wheel vs checkout-backed tests. |

Require a 24-hour soak and two independent installation or upgrade passes (or an
owner-approved shorter soak recorded with reason, risk, evidence, and rollback
plan on #1441 before publication). Follow the [v3.0.0 runbook](v300-release-runbook.md).
