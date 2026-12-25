# v3.2.0 qualification contract and evidence matrix

This immutable contract defines acceptance for #1485. Record observations on
the release PR, #1485 and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-3.2.0-py3-none-any.whl`, `code_mower-3.2.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v3.2.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==3.2.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v3.1.0 (#1483, `f0f840763c1f4de05d3de102f63a0ca649dfc899`) and these 23
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1484 | `8c4c492be77c976b7881cf1d2f68e0a431578684` | Add Tier-2 `docs/SECURITY.md`, verify skill, and v3.2.0 roadmap |
| #1490 | `361d76f5c3fb58465e52795ce6d4295c412f09ac` | Scaffold tier-appropriate `docs/SECURITY.md` templates in `init` |
| #1488 | `2d5ab6a8f1fd1f48bdc414e8a71ee6086a71c3ef` | Resolve v3.1.0 graduated P2 follow-ups (#1474, #1477, #1478) |
| #1487 | `bb22db622b1ed250fbc39011603fbda14d906706` | Add control-plane worker drain/resume client |
| #1492 | `c74567f4fe48e2912544d6e435eaf01b056f48fe` | Handle timeout heredocs, fd redirections, and here-strings in `doctor_fleet` (#1473) |
| #1489 | `9facd31ecc612bc84172a64bc5336b2b425029b6` | Inject default-branch `docs/SECURITY.md` threat model into audit prompts |
| #1496 | `0bf6e8dc0fc42c479bb327f6fd723e4f3a70e787` | Add atomic CAS ownership checks for worker drain/resume |
| #1500 | `5d759cf463a8f2942887ce34c84289d50958319a` | Add effort-tiered audit classifier and policy schema support |
| #1502 | `f8ecfd6c4ea7e9d86ed74a5cd6c5e54641011efa` | Version SQLite auto-read policy cache tag to activate new fields on upgrade |
| #1503 | `2f8e583cf8e7e43bec451d7efdbf1c035de08d49` | Wire policy effort tiers into Codex, Claude, Antigravity, preflight, and worker |
| #1505 | `60096510e68332e25f0ca89bc26e4e0839913ff3` | Add opt-in PR stewarding policy schema and planners |
| #1506 | `60bda76b0cf0fdc98637df9d439254c33692f658` | Add fail-closed worker upgrade preflight and convergence checks |
| #1510 | `0862acc1efdfdc8fff79be3cdf65fa1e4e1b960e` | Add `doctor_fleet` `worker_host` isolation and strip worker token on SSH probes |
| #1516 | `fe6de2bacf37a1dc3ff4dbbe653907dbd5448e4f` | Add durable steward CI-comment claims store and non-halting config read |
| #1518 | `45fd60e6f0d797634df7e16ee5b4e346724cec15` | Add bounded preflight and drain-readiness helpers for worker upgrades |
| #1517 | `2f4917b91168f7b869cc6fee230ad50aaf5171b1` | Add snapshot-driven PR steward rolling CI comments |
| #1523 | `b636a11fce9a0f31758c2f083fd6f7366175b2c0` | Add steward branch-update client endpoint and durable pending/completed store |
| #1526 | `ab559c07a7b5bdf6f5248a4e0a0492ce899bb347` | Add validated status observer and drain-session helper for worker upgrades |
| #1527 | `d40afbf19816aab02e02b284370119a520bd94d9` | Add fail-closed `worker_upgrade.upgrade_worker_safely` orchestrator |
| #1528 | `75755c02dbf8a8e4c3007728066d4f15ef27d979` | Wire fail-closed behind-base PR branch auto-update into Reconciler |
| #1534 | `e2346ec1f694544ffd01470f242cf17a7d44ba97` | Add `upgrade_fleet` connection and Cloud Gate `/readyz` verification helpers |
| #1537 | `09b553e55c55ee80992007c4c0f7458df38be74b` | Add fleet upgrade config resolver, installed-CLI doctor subprocess, and renderer |
| #1540 | `c1b608b016942c120227458cff6a6d696d3f695d` | Add `code-mower upgrade --fleet` orchestrator and CLI wiring (Closes #1458) |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, package inventory, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 3.2.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v3.1.0 wheel (`446c29c0708ceec4589491dc2a0373df0a1e4e71ad4f8e3ced00a7f0faa554ca`, sdist `ccebe716f144257fdf6085c8054f5c13659e9ce1f82ea4fee0868a59cc207a19`) to the retained wheel and rehearse disposable rollback. |
| Cloud Gate & CLI v3.2.0 features | Verify default-branch `docs/SECURITY.md` injection and `init` templates, versioned SQLite policy cache + PR stewarding (rolling CI comments and behind-base auto-update), effort-tiered audit routing, and `code-mower upgrade --fleet` (dry-run/unit-verified pre-publication; live fleet rollout + `doctor --fleet` `0` failures post-publication). |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on #1485 before publication).
Follow the [v3.2.0 runbook](v320-release-runbook.md).
