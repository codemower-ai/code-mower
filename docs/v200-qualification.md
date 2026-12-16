# v2.0.0 qualification contract and evidence matrix

This immutable contract defines acceptance for #1160. Record observations on
the release PR, #1160 and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | The reviewed release PR's actual `mergeCommit.oid` after independent review, CI and `code-mower/gate` pass on its exact head |
| Candidate | A unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-2.0.0-py3-none-any.whl`, `code_mower-2.0.0.tar.gz`, `candidate.json` and `rehearsal.json` |
| Publication | Annotated `v2.0.0` tag peeling to the same SHA, verified candidate run ID, no-publish run, production PyPI run and non-publishing release-event run |
| Installed release | `code-mower==2.0.0` downloaded from canonical PyPI, with digests matching the retained artifacts and GitHub assets |

## Source inventory

Require v1.17.0 (#1344, `d325c761c9f49421a63829d3a4ad97da4f61c221`)
and these 34 commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1345 | `08ed25ee22f23bcdbdc4fd4a211d8a723d8e034f` | Adopt the zero-PAT App labeler |
| #1346 | `1e6fb42a91806f51be8559cccd9224a7aae6e6b8` | Record the published baseline and MCP tools |
| #1347 | `cc8bfdc0ca73fe577c5bc23e2a870d8b84fbf25a` | Bind waivers to the head and fingerprint findings |
| #1350 | `76fec63a55ed8936ea8d45198e5e06bc8147f3dc` | Check template rollout and isolate blind reviewers |
| #1348 | `a5c187306b1bab3e664013ae19796afc3fe3a899` | Handle org-secrets HTTP 422 and tune orphan scans |
| #1351 | `c967f30604b46b85a6e7cfd24cee99badc549682` | Publish audits in one job with step receipts |
| #1354 | `d19d8e951c00933bd667ba8af6ec2d627907f110` | Preserve macOS Keychain lookup |
| #1355 | `7277bece48b7d3f928d73abed3933a0a73acb4c9` | Migrate the labeler token to the apply step |
| #1349 | `575dac503ea27adf61db14e0f0c4e3be70246d69` | Bypass runner caches and add a smoke canary |
| #1357 | `c3e3aa5cda9b34f82da6cc11fbfaf911bd63f460` | Improve two-stage branch protection |
| #1356 | `cdd8304523a6ab47121dfc6cf24eb96252477b8b` | Verify a seeded defect and its fix |
| #1358 | `ab6e06f55204b20c831cd77b70e749bcb3be182e` | Separate shadow exits from auth errors and timeouts |
| #1360 | `120649387463abad6995be0bc9c01d4a2173301f` | Show 11 core commands |
| #1352 | `f298836631e945bda5b92d223102c98970b84911` | Validate Open Merge-Bar Policy Spec v2 |
| #1362 | `541d4a701f39270ccfd2d3ef4e928c7950ff96e0` | Load optional integrations lazily |
| #1359 | `8ea4cd3bcff6cf07026971c3e851c433bb963946` | Evaluate calibrated auto-approval |
| #1364 | `f0a099b076bab3ea55faea8fee411938abccc30c` | Plan v2 onboarding |
| #1365 | `7d7a66fda933668a4ae3b6276015b16af4f1e10c` | Deduplicate dispatch and verify verdict payloads |
| #1366 | `79ca4c077ed7e3416e784e2dad81d5f3d26296f3` | Plan owner notifications and fix rounds |
| #1367 | `fc853d4f4faf093de6907fcef0134c4fa3cf4424` | Document zero-workflow onboarding |
| #1368 | `e54cde675a51c566ffdabd5b20c6062599d1d107` | Expose opt-in auto-approval in policy |
| #1363 | `a9b819f6519b085d0b79aedc5e14abd45545483c` | Evaluate Antigravity shadow evidence |
| #1369 | `51542acccaf04cc6f8851505faeaa71f2a8d12cc` | Check Actions cost and smoke rehearsal |
| #1370 | `a0ab75eea92ae82006459660cf54f28aaa460aba` | Discover policy and check workflow posture |
| #1361 | `1fc61c6e7abb50028eafe8b1bf2053fe7db9c5a6` | Stop vendoring decisions and P2 modules |
| #1371 | `607cddfed4c063f34df3311d3c4d4a248f908bb3` | Expose shadow graduation and MCP policy summary |
| #1372 | `56210d55fb1bc21569572bcab8d0558865c44110` | Wire v2 init and upgrade previews |
| #1373 | `7985b6a52ccbe7e86c7783a4ac11242dae1754ce` | Allow 60 seconds for runner smoke |
| #1374 | `0f330b473199cf0d96f9bc064650c78a1e77c632` | Bound App mutations and extend webhook metadata |
| #1375 | `b3842aa036aaa59adc830dd5bd38fa4f8b7b8af9` | Expose dispatch options and verdict ingestion |
| #1376 | `2a8afa5f103f215d7b164ffa356725bba39b1e2b` | Reconcile v2 policy, PR operations and advisory eligibility |
| #1377 | `12b5e02e45e5fb3c7d914f8d0fe24a043b07b44f` | Grant labeler pull request write permission |
| #1378 | `7745c47b3e6067c774a6d586727d282bf02dfe2c` | Enforce preflight budget and offer a pre-push hook |
| #1379 | `e0e3b2ed65366fc127e971435d5688b47458bf25` | Stop oversized PRs before hosted audit dispatch |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source and installation | Privacy, docs, package inventory and Python 3.12 through 3.14 CI pass. A clean Python 3.12 installation prints `code-mower 2.0.0` and imports from the installed wheel. No service starts. Extras remain opt-in. |
| Upgrade and rollback | Upgrade the canonical v1.17.0 wheel to the retained wheel, then restore v1.17.0 in disposable state. Verify synthetic state hashes throughout. Previous wheel SHA-256 `14f7189953415680d52e1d4c6cd5a4de551a63966f33ad83a144593222f384d7` and sdist SHA-256 `65d5d0887543b3dd70c805ad1ee4dd8f77b7ce5fc47d5d63245fec647e338432`. |
| Cloud and Actions | `github_app/audit_dispatch.py` rejects invalid verdicts and deduplicates each lane at the exact head. `github_app/owner_and_fix_ops.py` bounds notifications and fixes to trusted evidence. Verify `active_pr_ops` separately from status-only operation, a single gate publisher and one-job publication receipts. |
| Policy and onboarding | `policy_spec.py` rejects invalid controls. `doctor_checks/policy_v2.py` finds obsolete workflows. Verify the Actions cost check and read-only MCP `policy_summary`. Exercise `onboarding_v2.py` previews, managed-file protection, staged CI and gate setup, and offline `smoke.py` failure and recovery. |
| CLI and authority | Verify 11 core commands and lazy loading in `integration_plugins.py`. `auto_approve.py` defaults to off and fails closed on missing evidence. Protected paths require owner review. `shadow_graduation.py` reports evidence without granting authority. |
| Size and rollout | Test preflight warning, refusal, local exception and pre-push hook. Check hosted `max_pr_lines` and `max_pr_files` independently, including dispatch suppression. Verify waiver binding, reviewer isolation, shadow error classes, runner smoke, fleet probes and labeler permissions. |
| Regression coverage | Include `tests/lineage_consumer_fixtures.py` with preflight tests. Recheck Board, Graphify, Slack, metadata-only telemetry, hosted capability and privacy. Existing Actions installations remain compatible with v1.17.0 workflows. |
| Publication and reinstall | Verify `scripts/release_candidate.py resolve-run` against complete paginated results and verify both manifests. Require owner approval before tagging. Verify without publishing before PyPI, then compare public bytes and verify the release event skips both publish jobs. |

Require a 24-hour soak and two independent clean installation or upgrade
passes. An owner-approved shorter soak requires the reason, risk, independent
evidence and rollback plan on #1160 before publication.

Follow the [v2.0.0 runbook](v200-release-runbook.md). Stop for changed source
or packaged docs, missing or expired artifacts, or a failed, ambiguous or
rerun candidate. A replacement requires newly reviewed release source.
Keep raw source, diffs, credentials, local paths, prompts, transcripts,
provider output and private operator state out of public evidence.
