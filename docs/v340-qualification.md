# v3.4.0 qualification contract and evidence matrix

This immutable contract defines acceptance for #1574. Record observations on
the release PR, #1574 and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-3.4.0-py3-none-any.whl`, `code_mower-3.4.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v3.4.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==3.4.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v3.3.1 (#1569, `d017cb0db077e86f956fa56c5abc460aaddd84c9`) and these 16
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1572 | `01ff57a15b0f6a52fca5c246287a3e4e7c643b6d` | Suppress self-echo gate status and non-terminal CI webhooks |
| #1573 | `4f3b90a4f8f1bc86f19cdfd22fc39ad3fd21a9f8` | Update architecture, v3.3.1 live posture, v3.4.0 roadmap, and remaining doc pins |
| #1576 | `7b0523331d7d1c04c0edac5b97339d81d29e6c6a` | Resolve P2 follow-ups #1557 & #1568 and extend `render_release.py` to supporting docs |
| #1575 | `1a9f1900a98d868d132fa54197afcfe47d3f901f` | Add `--worker-host` parity to `fleet_heartbeat.py` and compact table to `doctor --fleet` |
| #1577 | `546b876e196f82a290b9cd6c904f453bc7eaabc7` | Broaden fail-closed CI scope classifier and add deterministic test sharding |
| #1578 | `e3c1c4f0bf60aa408c9c21cd294ad29e20d88bf4` | Normalize `worker_id` hostname drift and add `--skip-cloud-gate` `/livez` resilience |
| #1584 | `a36d69902f2e9200d2845ce2ba373185a55bedff` | Extract Cloud Gate and worker health checks from `doctor_fleet.py` |
| #1582 | `c3e296d8d523403bb01b7aa9dc9a55357da75d93` | Defer 55 eager subcommand imports in `cli.py` (`740ms` -> `16ms` cold import) |
| #1588 | `cf9a0da7b8c89ff0c2b286250067d6eaad3ab77a` | Add honest `cli.py` lazy boundary edges to scope classifier and fix `test_app_create` flake |
| #1579 | `8a6a08fe9d662449b5d7758d7a4a12167dba4aab` | Add bounded trailing-edge commit-SHA webhook debounce |
| #1587 | `519a139e49b0b8942f758186f28fbc8782b120ff` | Extract metadata models from `github_app/reconciler.py` |
| #1583 | `8016b941df06ca6ef7d72d4b95967f1bfe83a6ea` | Shard Python 3.12 unit tests 3-way in parallel CI matrix |
| #1580 | `1a229be5fb0ed66fc10073267f78371fcfcf3658` | Isolate Devin CLI audit lane from PR workspace config and operator home |
| #1590 | `9693624f6b176db685aadddb0873ceadcc9a23c3` | Split monolithic `tests/test_release_hygiene.py` into 4 cohesive modules |
| #1589 | `33deb9588d1a0a946b7e72351fdc8651b480bb3d` | Split monolithic `tests/test_github_app.py` into 5 cohesive modules |
| #1591 | `473024830b065f97062d193cd73af1cb17b44d96` | Restore `test_release_hygiene.py` imports and forward `monotonic` clock in `self_update` |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, package inventory, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 3.4.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v3.3.1 wheel (`6eae7a14ea9dd723e7716efb5e41f43ca60d095284d78a61982458299134c105`, sdist `d605be6a5270b1a7058e7f0215f0445324447dd29b39e0d5982b8977c03394a2`) to the retained wheel and rehearse disposable rollback. |
| Release features | Verify 3-way sharded CI, lazy CLI module import, bounded webhook debouncer (`tests/test_webhook_debounce.py`), hostname-normalized `upgrade --fleet`, and Devin CLI isolation (`tests/test_devin_cli_audit_pr.py`). |
| Post-publication fleet | After canonical PyPI publication and fleet rollout, verify `code-mower doctor --fleet` (without `--skip-smoke`) passes with `0` failures across all configured worker lanes. |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on #1574 before publication).
Follow the [v3.4.0 runbook](v340-release-runbook.md).
