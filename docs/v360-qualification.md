# v3.6.0 qualification contract and evidence matrix

This immutable contract defines acceptance for v3.6.0. Record observations on
the release PR and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-3.6.0-py3-none-any.whl`, `code_mower-3.6.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v3.6.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==3.6.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v3.5.0 (#1608, `9644acd3d2de300a230366a32f0508215aec791c`) and these 8
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1609 | `1ca1d4b9ba921e9736370b5b555c60a113ac16ba` | Sync live v3.5.0 posture, architecture, and publish v3.6.0 roadmap |
| #1610 | `eeb44d217fce182f611507351c917603c5bcd695` | Harden PyPI lookup and fleet `gh api` calls with bounded retries |
| #1611 | `29a17c151d6c0ecee457c69074846d1a0189bd80` | Deduplicate `provider_catalog_snapshot` events with UUIDv5 and 24h local TTL |
| #1615 | `d6f8eaba8727b5f9a57979078eb366203cb6869e` | Move fleet upgrade orchestration from `doctor_fleet.py` to `fleet_thin_upgrade.py` |
| #1612 | `bf037926a6977698cc0fe80bf37f6796efe8c18a` | Resolve v3.5.0 graduated P2 follow-ups (`#1604`, `#1605`, `#1606`) |
| #1613 | `3daa64f0e623bc4e54bcfebf15543fc83f887eb8` | Emit opt-in Cloud Gate internal evaluation and PR lifecycle events (`gate_events.py`) |
| #1618 | `f9fdfef473b05425c22d81c797874f975ea730bf` | Extract P2 follow-up helpers from `reconciler.py` into `gate_decisions.py` |
| #1619 | `1bbe321cfc60970cac122ae1e57b6b6087ad0eb0` | Add `--wait` governance UX flag for `code-mower/gate` (`decide_wait.py`) |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, package inventory, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 3.6.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v3.5.0 wheel (`11706110996befde132b43e781db38482d19b035b345eff40e9001dd22f3e4fd`, sdist `e036d82b7240426d64cca13c5046b49fc8d556ec1048164df88730b6c0f2d438`) to the retained wheel and rehearse disposable rollback. |
| Release features | Verify Cloud Gate internal events (`tests/test_gate_events.py`), `decide --post --wait` (`tests/test_decisions.py`), `provider_catalog_snapshot` dedup (`tests/test_provider_catalog_dedup.py`), retry hardening (`tests/test_self_update.py`, `tests/test_doctor_fleet.py`), v3.5.0 P2 fixes (`tests/test_cloud_gate_telemetry.py`, `tests/test_fleet_heartbeat.py`), and extractions (`tests/test_upgrade_fleet.py`, `tests/test_github_app_gate_decisions.py`). |
| Post-publication fleet | After canonical PyPI publication, Railway Cloud Gate + worker/CLI rollout, and CodeMower.com `release-facts` + `npm run release:parity` sync, verify `code-mower doctor --fleet` (without `--skip-smoke`) passes with `0` failures across all configured worker lanes. |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on the release PR before
publication). Follow the [v3.6.0 runbook](v360-release-runbook.md).
