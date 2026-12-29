"""Unit tests for PR Stewarding behind-base branch auto-update (v3.2.0 Track 2b-2b)."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from code_mower import builder_lineage as lineage_core
from code_mower.github_app import GitHubAppAuthError, GitHubAppClient, InstallationTokenProvider, PermissionProfileError, PullRequestSnapshot, RawHttpResponse, Reconciler, policy_parity
from code_mower.github_app.state_store import GateStateStore, GateStateStoreError
from tests.test_github_app import FakeGitHubServer, _dummy_signer, _json_response, _make_config, _token_response

REPO = "acme/widget"
SHA_A, SHA_B, SHA_C, SHA_D, SHA_E = "a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40


class _StewardBranchServer(FakeGitHubServer):
    def __init__(self) -> None:
        super().__init__(profile_name="active_pr_ops", allow_actions_read=True)
        self.update_calls: list[tuple[str, dict[str, Any]]] = []
        self.update_status, self.update_headers = 202, {}

    def auth_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        req = json.loads(body.decode("utf-8")) if body else {}
        exp, perms = datetime.fromtimestamp(self.clock() + 3600, tz=timezone.utc), req.get("permissions") or {}
        if perms.get("contents") == "write":
            return _json_response(201, {"token": "ghs_single_repo_steward", "expires_at": exp.strftime("%Y-%m-%dT%H:%M:%SZ"), "permissions": dict(perms), "repository_selection": "selected", "repositories": [{"full_name": f"acme/{r}"} for r in (req.get("repositories") or ())]})
        return _token_response(expires_at=exp, permissions=dict(self.profile.required_permissions) | {"actions": "read"})

    def api_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        path = url.split("https://api.github.com", 1)[1].partition("?")[0]
        tail, pl = path.strip("/").split("/")[3:], (json.loads(body.decode("utf-8")) if body else {})
        if method == "PUT" and len(tail) == 3 and tail[0] == "pulls" and tail[2] == "update-branch":
            self.update_calls.append((path, pl))
            return _json_response(202, {"message": "Updating pull request branch."}) if self.update_status == 202 else _json_response(self.update_status, {"message": "conflict"}, headers=self.update_headers)
        if method == "GET" and len(tail) == 2 and tail[0] == "pulls" and tail[1].isdigit():
            pr = self.prs.get((REPO, int(tail[1])))
            if pr is not None and "comments" not in pr:
                return _json_response(200, {**pr, "comments": len(self.comments.get((REPO, int(tail[1])), ()))})
        return super().api_transport(method, url, headers, body, timeout)

    def setup_pr(self, pr_num: int, *, head_sha: str = SHA_A, mergeable_state: str | None = "behind", files: list[dict[str, Any]] | None = None, private: bool | None = None, comments: list[dict[str, Any]] | None = None) -> None:
        self.set_pr(REPO, pr_num, head_sha=head_sha, labels=("builder:cursor",), repo_private=private)
        pr, fl = self.prs[(REPO, pr_num)], (files if files is not None else [{"filename": "src/app.py", "status": "modified", "additions": 3, "deletions": 1}])
        pr.update({"changed_files": len(fl), "mergeable": True, "mergeable_state": mergeable_state})
        pr["head"].update({"ref": "cursor/steward-demo", "repo": {"id": 101, "full_name": REPO}})
        self.files[(REPO, pr_num)] = fl
        if comments is not None:
            self.comments[(REPO, pr_num)] = comments
        self.set_checks(REPO, head_sha, [{"name": "ci/unit", "head_sha": head_sha, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])


def _make_client(srv: _StewardBranchServer) -> GitHubAppClient:
    cfg = replace(_make_config(profile_name="active_pr_ops", repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app"), allow_auto_merge=True)
    return GitHubAppClient(InstallationTokenProvider(cfg, transport=srv.auth_transport, signer=_dummy_signer, clock=srv.clock), transport=srv.api_transport, clock=srv.clock, sleep=srv.clock.sleep, allow_auto_merge=True)


def _lineage_body(pr_num: int, head_sha: str) -> str:
    ep = lineage_core.Episode(sequence=1, repo=REPO, pr_number=pr_num, branch="cursor/steward-demo", source_lane="cursor", destination_lane="codex", expected_head=SHA_B, resulting_head=head_sha, writer_state=next(iter(lineage_core.HANDOFF_WRITER_STATES)))
    return lineage_core.render(lineage_core.Chain.from_arrivals(lineage_core.Target(REPO, pr_num, "cursor/steward-demo", head_sha), [ep]))


def _snap(pr_num: int, pol: policy_parity.RepoPolicy, **kw: Any) -> PullRequestSnapshot:
    return PullRequestSnapshot(**{**dict(repo=REPO, repo_id=101, pr_number=pr_num, head_sha=SHA_A, state="open", draft=False, author="contributor", labels=("builder:cursor",), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), repo_policy=pol), **kw})


def _run_upd(rec: Reconciler, snap: PullRequestSnapshot, pr: dict[str, Any]) -> tuple[str, str | None]:
    return rec._reconcile_pr_steward_branch_update(snap, pr, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)


class PrStewardBranchUpdateTests(unittest.TestCase):
    def test_reconciler_behind_base_cap_lineage_and_pre_ops_ordering(self) -> None:
        srv = _StewardBranchServer()
        pol = policy_parity.RepoPolicy(steward_auto_update_branch=True, owner_logins=("owner",))
        with GateStateStore(":memory:", clock=srv.clock) as store:
            def _mk_rec(*, cli: GitHubAppClient | None = None, policies: dict[str, policy_parity.RepoPolicy] | None = None, st: GateStateStore | None = store) -> Reconciler:
                return Reconciler(cli or _make_client(srv), clock=srv.clock, repo_policies={REPO: pol} if policies is None else policies, state_store=st, trusted_audit_app_slugs=("code-mower-app",))
            _conf = lambda pr_num: {**json.loads(json.dumps(srv.prs[(REPO, pr_num)])), "comments": 0}  # noqa: E731
            rec, ops_called, merge_called = _mk_rec(), [], []
            orig_ops, orig_merge = rec._reconcile_active_pr_ops, rec._maybe_auto_merge_pr
            rec._reconcile_active_pr_ops = lambda snap, *a, **k: (ops_called.append((snap.pr_number, str(k.get("event_action")), str(k.get("previous_head_sha")))), orig_ops(snap, *a, **k))[1]  # type: ignore[method-assign]
            rec._maybe_auto_merge_pr = lambda snap, *a, **k: (merge_called.append(snap.pr_number), orig_merge(snap, *a, **k))[1]  # type: ignore[method-assign]
            srv.setup_pr(11, head_sha=SHA_A)
            rec.reconcile_pr(REPO, 11, event_action="synchronize", previous_head_sha=SHA_D)
            self.assertEqual((rec._pr_poll_freshness[f"{REPO}#11"][2], ops_called), ("code-mower/gate:branch_update_pending", [(11, "synchronize", SHA_D)]))
            rec.reconcile_pr(REPO, 11)
            self.assertEqual((len(srv.update_calls), merge_called), (1, []))
            srv.clock.sleep(106.0)
            rec.reconcile_pr(REPO, 11)
            self.assertEqual((len(srv.update_calls), merge_called), (1, [11]))
            for sha in (SHA_B, SHA_C):
                srv.setup_pr(11, head_sha=sha)
                rec.reconcile_pr(REPO, 11)
            rec2 = _mk_rec()
            srv.setup_pr(11, head_sha=SHA_D)
            rec2.reconcile_pr(REPO, 11)
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 11)), (3, (3, frozenset({SHA_A, SHA_B, SHA_C}))))
            for n, fl in ((12, [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 1, "deletions": 0}]), (14, [{"filename": "src/new.py", "status": "renamed", "additions": 1, "deletions": 0}]), (51, [{"filename": "src/dup.py", "status": "modified", "additions": 1, "deletions": 0}] * 2)):
                srv.setup_pr(n, files=fl)
            srv.setup_pr(15)
            srv.prs[(REPO, 15)]["base"]["ref"] = "release/v1"
            srv.setup_pr(16)
            [rec2.reconcile_pr(REPO, pr_n) for pr_n in (12, 14, 15, 51)]
            _mk_rec(st=None).reconcile_pr(REPO, 16)
            srv.update_status = 422
            srv.setup_pr(13)
            [rec2.reconcile_pr(REPO, 13) for _ in range(2)]
            srv.update_status, srv.update_headers = 429, {"retry-after": "1"}
            srv.setup_pr(18)
            rec2.reconcile_pr(REPO, 18)
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 13), store.get_steward_branch_update(REPO, 18), rec2._pr_poll_freshness[f"{REPO}#18"][2]), (5, (1, frozenset({SHA_A})), (0, frozenset()), "code-mower/gate:steward_branch_update_retry"))
            srv.clock.sleep(2.0)
            srv.update_status, srv.update_headers = 202, {}
            rec2.reconcile_pr(REPO, 18)
            srv.setup_pr(28)
            rec_ambig, ambig_merge = _mk_rec(), []
            rec_ambig._maybe_auto_merge_pr = lambda snap, *a, **k: (ambig_merge.append(snap.pr_number), False)[1]  # type: ignore[method-assign]
            rec_ambig._client.update_pr_branch = lambda *a, **k: (_ for _ in ()).throw(GitHubAppAuthError("reset"))  # type: ignore[method-assign]
            rec_ambig.reconcile_pr(REPO, 28)
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 18), store.get_steward_branch_update(REPO, 28), ambig_merge), (6, (1, frozenset({SHA_A})), (1, frozenset({SHA_A})), []))
            srv.setup_pr(31, comments=[{"id": 501, "body": "Just discussing `CODE_MOWER_BUILDER_LINEAGE` in prose.", "user": {"login": "random", "type": "User"}}])
            srv.setup_pr(45, comments=[{"id": 545, "body": _lineage_body(45, SHA_A), "user": {"login": "owner", "type": "User"}}])
            [rec2.reconcile_pr(REPO, n) for n in (31, 45)]
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 45)), (7, (0, frozenset())))
            for pr_n, body, author in ((32, _lineage_body(32, SHA_A), "owner"), (37, '<!-- CODE_MOWER_BUILDER_LINEAGE {"v":1} -->', "random")):
                srv.setup_pr(pr_n)
                rec_m = _mk_rec()
                orig_mint = rec_m._client.token_provider.mint_auto_merge_token
                rec_m._client.token_provider.mint_auto_merge_token = lambda slug_arg, n=pr_n, b=body, a=author, m=orig_mint: (srv.comments.__setitem__((REPO, n), [{"id": 500 + n, "body": b, "user": {"login": a, "type": "User"}}]), m(slug_arg))[1]  # type: ignore[method-assign]
                self.assertEqual(_run_upd(rec_m, _snap(pr_n, pol), _conf(pr_n)), ("drifted", None))
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 32)), (7, (0, frozenset())))
            for pr_n, mut in ((33, lambda p: p["base"].__setitem__("sha", SHA_B)), (34, lambda p: p.__setitem__("draft", True)), (35, lambda p: p.__setitem__("labels", [{"name": "builder:codex"}])), (39, lambda p: p.__setitem__("changed_files", 2)), (42, lambda p: p.__setitem__("updated_at", "2026-12-08T00:00:00Z"))):
                srv.setup_pr(pr_n)
                srv.prs[(REPO, pr_n)]["base"]["sha"] = SHA_A
                confirmed = _conf(pr_n)
                mut(srv.prs[(REPO, pr_n)])
                self.assertEqual(_run_upd(rec2, _snap(pr_n, pol, base_sha=SHA_A), confirmed), ("drifted", SHA_A))
            srv.setup_pr(36, head_sha=SHA_A)
            rec_stale = _mk_rec()
            orig_put = rec_stale._client.update_pr_branch
            rec_stale._client.update_pr_branch = lambda *a, **k: (srv.prs[(REPO, 36)]["head"].__setitem__("sha", SHA_B), setattr(srv, "update_status", 422), orig_put(*a, **k))[2]  # type: ignore[method-assign]
            self.assertEqual(_run_upd(rec_stale, _snap(36, pol), _conf(36)), ("drifted", SHA_B))
            srv.update_status = 202
            srv.setup_pr(38, mergeable_state="clean", private=False)
            cli_cfg, cfg_reads = _make_client(srv), []
            cli_cfg._allow_single_file_config_read = True
            cli_cfg.get_default_branch_policy_text = lambda *a, **k: (cfg_reads.append(a), (_ for _ in ()).throw(GitHubAppAuthError("transient")))[1]  # type: ignore[method-assign]
            rec_cfg, pr38_conf = _mk_rec(cli=cli_cfg, policies={}), _conf(38)
            self.assertEqual((_run_upd(rec_cfg, _snap(38, pol), pr38_conf), cfg_reads), (("skipped", None), []))
            srv.prs[(REPO, 38)]["mergeable_state"] = pr38_conf["mergeable_state"] = "behind"
            self.assertEqual((_run_upd(rec_cfg, _snap(38, pol), pr38_conf), len(cfg_reads)), (("retry", None), 1))
            def _mk_auto(pol_obj: policy_parity.RepoPolicy, pol_fn: Any) -> Reconciler:
                cli_a = _make_client(srv)
                cli_a._allow_single_file_config_read = cli_a._allow_policy_auto_read = True
                cli_a.get_default_branch_policy_text = pol_fn  # type: ignore[method-assign]
                r_a = _mk_rec(cli=cli_a, policies={})
                r_a._repo_policies[REPO], r_a._policy_branches[REPO], r_a._policy_cached_at[REPO] = pol_obj, r_a._branch_tag("main"), srv.clock()
                return r_a
            auto_reads: list[Any] = []
            rec_auto = _mk_auto(pol, lambda *a, **k: (auto_reads.append(a), ("version: 2\nsteward:\n  auto_update_branch: false\n", ".code-mower/policy.yml", SHA_A))[1])
            self.assertEqual((_run_upd(rec_auto, _snap(38, pol), pr38_conf), len(auto_reads), REPO in rec_auto._repo_policies), (("drifted", SHA_A), 1, False))
            dup_c = [{"id": 1, "body": "a", "user": {"login": "u"}}, {"id": 1, "body": "dup", "user": {"login": "u"}}]
            srv.setup_pr(41, comments=dup_c)
            srv.prs[(REPO, 41)]["comments"] = 2
            self.assertEqual((_run_upd(rec2, _snap(41, pol), {**srv.prs[(REPO, 41)], "comments": 0}), _run_upd(rec2, _snap(41, pol, comments=tuple(dup_c)), srv.prs[(REPO, 41)]), _run_upd(rec2, _snap(41, pol, comments=({"id": 1, "body": "a", "user": {"login": "u"}}, {"id": 2, "body": "b", "user": {"login": "u"}})), srv.prs[(REPO, 41)])), (("drifted", SHA_A), ("skipped", None), ("skipped", None)))
            store.try_reserve_steward_branch_update(REPO, 38, head_sha=SHA_A, now=srv.clock())
            self.assertEqual(_run_upd(rec2, _snap(38, pol, comments=({"id": 599, "body": _lineage_body(38, SHA_A), "user": {"login": "owner"}},)), pr38_conf), ("ambiguous", None))
            srv.setup_pr(40)
            rec_meta = _mk_rec()
            rec_meta._client.update_pr_branch = lambda *a, **k: (srv.clock.sleep(95.0), srv.prs[(REPO, 40)].__setitem__("labels", [{"name": "builder:codex"}]), (_ for _ in ()).throw(GitHubAppAuthError("reset")))[2]  # type: ignore[method-assign]
            self.assertEqual((_run_upd(rec_meta, _snap(40, pol), _conf(40)), store.get_steward_branch_update_status(REPO, 40, head_sha=SHA_A, now=srv.clock() + 45.0)), (("drifted", SHA_A), "pending"))
            srv.setup_pr(43)
            rec_nr, nr_ops, nr_merges = _mk_rec(), [], []
            rec_nr._reconcile_active_pr_ops = lambda snap, *a, **k: (nr_ops.append(snap.pr_number), srv.prs[(REPO, 43)].__setitem__("labels", [{"name": "builder:codex"}]), None)[2]  # type: ignore[method-assign]
            rec_nr._maybe_auto_merge_pr = lambda snap, *a, **k: (nr_merges.append(snap.pr_number), False)[1]  # type: ignore[method-assign]
            rec_nr.reconcile_pr(REPO, 43)
            self.assertEqual((nr_ops, nr_merges, rec_nr._pr_poll_freshness[f"{REPO}#43"][2]), ([43], [], "code-mower/gate:steward_metadata_drifted"))
            srv.setup_pr(44)
            rec_slow = _mk_rec()
            orig_slow_put = rec_slow._client.update_pr_branch
            rec_slow._client.update_pr_branch = lambda *a, **k: (srv.clock.sleep(95.0), orig_slow_put(*a, **k))[1]  # type: ignore[method-assign]
            rec_slow.reconcile_pr(REPO, 44)
            srv.setup_pr(46)
            rec_local = _mk_rec()
            rec_local._client.update_pr_branch = lambda *a, **k: (_ for _ in ()).throw(PermissionProfileError("expired_token"))  # type: ignore[method-assign]
            self.assertEqual((store.get_steward_branch_update_status(REPO, 44, head_sha=SHA_A, now=srv.clock() + 45.0), _run_upd(rec_local, _snap(46, pol), _conf(46)), store.get_steward_branch_update(REPO, 46)), ("pending", ("skipped", None), (0, frozenset())))
            rec_err = _mk_rec()
            rec_err._state_store = type("_BadStore", (), {"get_steward_branch_update_status": lambda *a, **k: (_ for _ in ()).throw(GateStateStoreError("locked"))})()  # type: ignore[assignment]
            self.assertEqual(_run_upd(rec_err, _snap(46, policy_parity.RepoPolicy(steward_auto_update_branch=False)), _conf(46)), ("ambiguous", None))
            srv.setup_pr(47, head_sha=SHA_E)
            [srv.add_attested_audit(REPO, SHA_E, lane=ln, verdict="PASS", pr_numbers=(47,)) for ln in ("codex", "claude")]
            rec_ok, ok_calls, ok_events = _mk_rec(), [], []
            orig_steward, orig_ok_ops = rec_ok._reconcile_pr_steward_branch_update, rec_ok._reconcile_active_pr_ops
            rec_ok._reconcile_active_pr_ops = lambda s, *a, **k: (ok_events.append((k.get("event_action"), k.get("previous_head_sha"))), orig_ok_ops(s, *a, **k))[1]  # type: ignore[method-assign]
            rec_ok._reconcile_pr_steward_branch_update = lambda s, *a, **k: (ok_calls.append(s.pr_number), ("drifted", SHA_E) if len(ok_calls) == 1 else orig_steward(s, *a, **k))[1]  # type: ignore[method-assign]
            rec_ok.reconcile_pr(REPO, 47, event_action="synchronize", previous_head_sha=SHA_D)
            self.assertEqual((len(ok_calls), ok_events), (2, [("synchronize", SHA_D), ("poll", "")]))
            pol48_txt = "version: 2\nsteward:\n  auto_update_branch: true\n"
            pol48 = policy_parity.parse_repo_policy_text(pol48_txt)
            for pr_n, mut, exp in ((48, lambda p: p.__setitem__("draft", True), SHA_A), (49, lambda p: p["base"]["repo"].__setitem__("private", True), SHA_A), (50, lambda p: srv.comments.__setitem__((REPO, 50), [{"id": 550, "body": _lineage_body(50, SHA_A), "user": {"login": "owner"}}]), None)):
                srv.setup_pr(pr_n, private=False)
                ord_reads: list[int] = []
                rec_ord = _mk_auto(pol48, lambda *a, n=pr_n, m=mut, r=ord_reads, **k: (r.append(1), m(srv.prs[(REPO, n)]) if len(r) == 2 else None, (pol48_txt, ".code-mower/policy.yml", SHA_A))[2])
                self.assertEqual((_run_upd(rec_ord, _snap(pr_n, pol48), _conf(pr_n)), len(ord_reads)), (("drifted", exp), 2))

    def test_transient_unknown_mergeability_retries_before_settling(self) -> None:
        srv = _StewardBranchServer()
        pol = policy_parity.RepoPolicy(steward_auto_update_branch=True, owner_logins=("owner",))
        with GateStateStore(":memory:", clock=srv.clock) as store:
            rec = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store, trusted_audit_app_slugs=("code-mower-app",))
            _conf = lambda pr_num: {**json.loads(json.dumps(srv.prs[(REPO, pr_num)])), "comments": 0}  # noqa: E731
            # Eligible PR with unknown mergeability returns retry (never settles as success) and updates once GitHub resolves behind.
            for pr_n, mergeable, state in ((60, None, "unknown"), (61, None, None), (62, None, "behind"), (63, True, "unknown")):
                srv.setup_pr(pr_n, mergeable_state=state)
                srv.prs[(REPO, pr_n)]["mergeable"] = mergeable
                self.assertEqual(_run_upd(rec, _snap(pr_n, pol), _conf(pr_n)), ("retry", None))
            # End-to-end reconcile_pr keeps freshness in steward_branch_update_retry until mergeability resolves to behind.
            srv.setup_pr(64, head_sha=SHA_A, mergeable_state="unknown")
            srv.prs[(REPO, 64)]["mergeable"] = None
            [srv.add_attested_audit(REPO, SHA_A, lane=ln, verdict="PASS", pr_numbers=(64,)) for ln in ("codex", "claude")]
            rec.reconcile_pr(REPO, 64)
            self.assertEqual((len(srv.update_calls), rec._pr_poll_freshness[f"{REPO}#64"][2]), (0, "code-mower/gate:steward_branch_update_retry"))
            srv.prs[(REPO, 64)].update({"mergeable": True, "mergeable_state": "behind"})
            rec.reconcile_pr(REPO, 64)
            self.assertEqual((len(srv.update_calls), rec._pr_poll_freshness[f"{REPO}#64"][2]), (1, "code-mower/gate:branch_update_pending"))
            # Transient unknown mergeability on live_pr or post_pr also returns retry instead of skipped.
            for pr_n, flip_at in ((65, 1), (66, 2)):
                srv.setup_pr(pr_n, mergeable_state="behind")
                conf_pr = _conf(pr_n)
                rec_f = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
                orig_get, calls = rec_f._client.get_pull_request, [0]
                def _get_flip(*a: Any, n: int = pr_n, at: int = flip_at, orig: Any = orig_get, c: list[int] = calls, **k: Any) -> dict[str, Any]:
                    c[0] += 1
                    res = orig(*a, **k)
                    return {**res, "mergeable": None, "mergeable_state": "unknown"} if c[0] == at else res
                rec_f._client.get_pull_request = _get_flip  # type: ignore[method-assign]
                self.assertEqual(_run_upd(rec_f, _snap(pr_n, pol), conf_pr), ("retry", None))
            # Known non-behind, conflicting, malformed, draft, protected-path, or cap-reached PRs settle as skipped (never retry loop).
            for pr_n, mergeable, state, draft, files in (
                (67, False, "dirty", False, None),
                (68, False, "unknown", False, None),
                (69, True, "clean", False, None),
                (70, True, 123, False, None),
                (71, None, "unknown", True, None),
                (72, None, "unknown", False, [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 1, "deletions": 0}]),
            ):
                srv.setup_pr(pr_n, mergeable_state=state, files=files)  # type: ignore[arg-type]
                srv.prs[(REPO, pr_n)].update({"mergeable": mergeable, "draft": draft})
                snap_files = tuple(f["filename"] for f in files) if files else ("src/app.py",)
                self.assertEqual(_run_upd(rec, _snap(pr_n, pol, draft=draft, changed_files=snap_files), _conf(pr_n)), ("skipped", None))
            # Cap-reached PR (3 updates already recorded) with unknown mergeability must also skip rather than retry.
            srv.setup_pr(73, head_sha=SHA_D, mergeable_state="unknown")
            srv.prs[(REPO, 73)]["mergeable"] = None
            for prev_sha in (SHA_A, SHA_B, SHA_C):
                store.try_reserve_steward_branch_update(REPO, 73, head_sha=prev_sha, now=srv.clock())
                store.complete_steward_branch_update(REPO, 73, head_sha=prev_sha)
            self.assertEqual(_run_upd(rec, _snap(73, pol, head_sha=SHA_D), _conf(73)), ("skipped", None))
