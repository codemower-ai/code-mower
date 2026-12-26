# v3.3.0 qualification contract and evidence matrix

This immutable contract defines acceptance for #1545. Record observations on
the release PR, #1545 and the GitHub Release. Keep private evidence local.

## Identity

| Item | Required identity |
| --- | --- |
| Release source | Reviewed release PR `mergeCommit.oid` after independent review, CI, and `code-mower/gate` pass on its exact head |
| Candidate | Unique successful attempt-1 `Code Mower Immutable Candidate` run on `main` at that SHA |
| Artifacts | Retained `code_mower-3.3.0-py3-none-any.whl`, `code_mower-3.3.0.tar.gz`, `candidate.json`, and `rehearsal.json` |
| Publication | Annotated `v3.3.0` tag peeling to that SHA, verified candidate run ID, no-publish run, production PyPI run, and non-publishing release-event run |
| Installed release | `code-mower==3.3.0` from canonical PyPI with digests matching retained artifacts and GitHub assets |

## Source inventory

Require v3.2.0 (#1542, `f77f6d238403bdc4280876374a78d6acee8c8a84`) and these 14
commits in the release ancestry, listed in merge order.

| PR | Commit | Change |
| --- | --- | --- |
| #1543 | `792c935f8e09b120b40ca3a0eb81ec2980cb8752` | Align active docs with v3.2.0 and publish v3.3.0 roadmap |
| #1544 | `99cf0f738bffd0963c5742559ef236ddd03c1a75` | Trust only built-in probe inputs on legacy `doctor --probe-runtime` path |
| #1546 | `60189691757c0a86545f8efddaa89e9b724e5f61` | Resolve v3.2.0 worker upgrade and fleet verification P2 follow-ups (#1508, #1529, #1541) |
| #1548 | `43acd13b685d857f86c10a79293403c4f78614f3` | Default Antigravity preflight lane timeout to 900s with actionable timeout errors |
| #1549 | `2c603d39fca7ea5b172f6d73c8a207c094873ee9` | Add preset-aware `p2_round_limit` defaults and single-lane P2 convergence |
| #1553 | `da98abc0f0a7c4b7d7897c839616bcbd10bc6ba8` | Extract coordination and checkpoint primitives from `reconciler.py` into `github_app/coordination.py` |
| #1550 | `451901bc99f4dc1e18d36fac9453f8ec66d5c671` | Resolve reconciler steward P2 follow-ups (#1520, #1531) |
| #1554 | `845c784b84efa6b0f346b64644a44e7e92bb6257` | Replace 500-PR closed-branch scan cap with targeted per-branch PR lookup |
| #1547 | `7f7f8bbec514f67eb4cbde08c83cbcc50d5883dc` | Extend `scripts/render_release.py` to sync active-doc version pins |
| #1551 | `c4f8728960012cadf7485bba1bef4f8ae7bd5ee1` | Add `--refresh`, `pip --no-cache-dir`, and bounded PyPI propagation retry to `self-update` |
| #1555 | `7888acd62f697c33287f0af625156b197aba8b9a` | Stop non-exec shell heredoc propagation and track `tee` fd outputs in `doctor_fleet` (#1494) |
| #1556 | `318443420c02720e3ab57017835818ce8ce8969a` | Harden runner CLI auth probes and close probe PATH edge cases |
| #1560 | `97a96c3cd7241deb363fe50f8e3af50ab0f579b6` | Add `--worker-host` and `fleet.json:worker_host` to `fleet init-config` and `doctor --fleet` |
| #1561 | `ce2309b766bb13655853e1a8f285d56fcb79cd3f` | Extract web release-facts metadata scanner from `doctor_fleet.py` into `fleet_web_metadata.py` |

## Required observations

| Boundary | Acceptance |
| --- | --- |
| Source & install | Privacy, docs lifecycle, `render_release.py --check`, zero-drift CI/doc CLI contracts, package inventory, and Python 3.12–3.14 CI pass. Clean Python 3.12 install prints `code-mower 3.3.0`, imports from the installed wheel, and keeps extras opt-in. |
| Upgrade & rollback | Upgrade canonical v3.2.0 wheel (`770f0855e7a88bc5fb615b122143675f671ff6a77c3530d43c571114273f38c6`, sdist `f81139b55ffc8ffc309cb3739f42a37cc6c4e971e05837b22130af8660ab2b66`) to the retained wheel and rehearse disposable rollback. |
| Cloud Gate & CLI v3.3.0 features | Verify preset-aware `p2_round_limit` defaults + 3-round single-lane P2 convergence, unified `--worker-host` / `fleet.json:worker_host`, `self-update --refresh` + bounded PEP 691 propagation retry, targeted per-branch closed-PR lookup, hardened probe trust (`provider_probe_trust.py`), and `code-mower upgrade --fleet` + `doctor --fleet` (`0` failures post-publication). |

Require a 24-hour soak and two independent installation or upgrade passes (only
an owner-approved emergency patch may shorten the soak, after recording reason,
risk, independent evidence, and rollback plan on #1545 before publication).
Follow the [v3.3.0 runbook](v330-release-runbook.md).
