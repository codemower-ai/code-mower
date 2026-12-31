# v4.1.1 qualification contract and evidence matrix

This immutable contract defines acceptance for v4.1.1. Record observations on
the release PR and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-4.1.1-py3-none-any.whl`, `code_mower-4.1.1.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v4.1.1` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==4.1.1` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v4.1.0 (#1676, `0d260a4f3b37a88ce3a833741f19b15618db0fa6`) and these 6
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1677 | `937b243364ca6dcbc7db1f3564b0aab648762d61` | Sync active docs and roadmap with v4.1.0 |
| #1678 | `ea8a072bcc0b6b5eb7dfff0b8164e924c72f5601` | Harden `upgrade --fleet` PATH-probe, `uv` receipt, `pip --user`, and installer symlink checks (`#1665`) |
| #1680 | `bb95f3f9dece722daa797943be1c328fbde6d5a3` | Exempt verified pure file deletions from `pr_size` guardrail and summarize deleted-only files in oversized Claude diffs |
| #1682 | `fec22d86a9532f08825d0af306fda792c981881b` | Deterministic per-host+install `worker_id` and `/readyz` isolation for quarantined single-PR `ContractError` |
| #1681 | `02e00c85d875a3e407e60045bba16d3b83044c38` | Emit HMAC-signed `code_mower.gateInstallationSync.v1` payloads to `/api/internal/gate/sync-installation` for wildcard and installation webhooks |
| #1679 | `7ffff780599346fedea69774456fee04f689a438` | Stop flagging valid `CODE_MOWER_DECISION` comments without authorities and sort P0–P2 blocking findings ahead of P3s before truncation |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, `python -m code_mower.release_readiness --json`, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 4.1.1`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v4.1.0 wheel (`199db82bb761492f8822a91b49fd46be58d1dc80af21b8ed17720b85572920a0`, sdist `7608f89bb63ac537957e16470545d2529ab81da5607ce40d36879bf2a9330b1c`) to the retained wheel and rehearse disposable rollback. |
| Release features | Verify `upgrade --fleet` PATH-probe, `uv` receipt, `pip --user`, and installer symlink checks (`tests/test_upgrade_fleet.py`, `tests/test_self_update.py`, `tests/test_worker_upgrade.py`), pure-deletion `pr_size` exemption & oversized Claude diff summaries (`tests/test_github_app_pr_size_guardrail.py`, `tests/test_claude_audit_pr.py`), deterministic `worker_id` & `/readyz` `ContractError` quarantine (`tests/test_worker_daemon.py`, `tests/test_worker_service.py`, `tests/test_github_app_cli.py`, `tests/test_github_app_wildcard_allowlist.py`), HMAC-signed `code_mower.gateInstallationSync.v1` sync webhooks (`tests/test_gate_events.py`), and decision-marker & severity-sorting fixes (`tests/test_decisions.py`, `tests/test_github_app_gate_decisions.py`, `tests/test_blocked_findings_pr_comment.py`, `tests/test_preflight.py`, `tests/test_codex_audit_pr.py`, `tests/test_github_app_audit_dispatch.py`). |
| Post-publication fleet | After canonical PyPI publication, Railway Cloud Gate + worker/CLI rollout, and CodeMower.com `release-facts` + `npm run release:parity` sync, verify `code-mower doctor --fleet` (without `--skip-smoke`) passes with `0` failures across all configured worker lanes. |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on the release PR before
publication). Follow the [v4.1.1 runbook](v411-release-runbook.md).
