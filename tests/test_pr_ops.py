from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
import yaml
from code_mower import audit_labeler_lib as lib, audit_publication as pub, pr_ops, provider_capabilities
from tests.legacy_config_fixtures import dogfood_config, write_dogfood_config
ROOT, REPO, SHA1, SHA2 = Path(__file__).resolve().parents[1], "owner/repo", "a" * 40, "b" * 40
def _base_cfg() -> dict:
    return dict(provider_capabilities.normalize_config(dogfood_config()))
def _make_pr(*, number: int = 42, head_sha: str = SHA1, state: str = "open", author: str = "octocat", branch: str = "fix/neutral", labels: tuple[str, ...] = (), head_repo: str | None = REPO) -> dict:
    return {"number": number, "state": state, "commits": 1, "user": {"login": author}, "labels": [{"name": lbl} for lbl in labels], "head": {"sha": head_sha, "ref": branch, "repo": ({"full_name": head_repo} if head_repo else None)}, "base": {"ref": "main", "repo": {"full_name": REPO, "default_branch": "main"}}}
def _attested_pub_comment(*, pr_number: int = 42, head_sha: str = SHA1, lane: str = "codex", verdict: str = "PASS", run_id: int = 9001, comment_id: int = 7001, repo_id: int = 12345) -> tuple[dict, str, dict]:
    meta = {"schema": pub.SCHEMA, "repository_id": repo_id, "pr_number": pr_number, "head_sha_start": head_sha, "head_sha_end": head_sha, "lane": lane, "verdict": verdict, "created_at": 1_765_648_800, "source_run_id": 8001, "source_run_attempt": 1, "source_job_id": 8002}
    base_run = {"id": run_id, "path": pub.WORKFLOW, "name": pub.WORKFLOW_NAME, "event": "repository_dispatch", "run_attempt": 1, "repository": {"id": repo_id, "full_name": REPO}, "head_repository": {"id": repo_id}, "head_branch": "main", "head_sha": "c" * 40}
    return {"id": comment_id, "user": {"login": "github-actions[bot]"}, "body": pub.render(meta, base_run, comment_id), "created_at": "2026-12-13T18:00:01Z", "updated_at": "2026-12-13T18:00:01Z"}, pub.digest(pub.canonical(meta)), base_run
def _run_ops(*, action: str, pr: dict, cfg: dict | None = None, removed_label: str = "", added_label: str = "", expected_head_sha: str = "", comments: list[dict] | None = None, recheck_comments: list[dict] | None = None, reviews: list[dict] | None = None, check_runs: list[dict] | None = None, review_comments: dict[int, list[dict]] | None = None, commits: tuple[str, ...] = ("feat: change",), local_enabled: bool = True, dispatch_event: str = pr_ops.DEFAULT_DISPATCH_EVENT, run_payload: dict | list[dict] | None = None, jobs_payload: list[dict] | None = None, recheck_pr: dict | None = None, quiet_adds_trigger_events: bool = False, has_trigger_token: bool = True, defer_retry_delays: tuple[float, ...] = ()):
    calls, c_calls, r_calls, added, removed, dispatched = [0], [0], [0], [], [], []
    def _next(ctr: list[int], seq: list):
        idx = min(ctr[0], len(seq) - 1); ctr[0] += 1; return seq[idx]  # noqa: E702
    pr_seq, c_seq, r_seq = ([pr, recheck_pr] if recheck_pr is not None else [pr]), ([list(comments or []), list(recheck_comments)] if recheck_comments is not None else [list(comments or [])]), (list(run_payload) if isinstance(run_payload, list) else [dict(run_payload or {})])
    cache = lib.GitHubActionsAttestationCache(repo=REPO, tokens=(lib.GitHubToken("GITHUB_TOKEN", "t"),), actions_run_lookup=lambda _rid: dict(_next(r_calls, r_seq)), jobs_lookup=lambda _rid: list(jobs_payload or []), commit_pull_requests_lookup=lambda _s: [{"number": pr["number"], "head": {"sha": pr["head"]["sha"]}}], repository_lookup=lambda: {"id": 12345, "full_name": REPO, "default_branch": "main"})
    res = pr_ops.reconcile_pr_ops(
        repo=REPO, pr_number=pr["number"], event_action=action, cfg=cfg or _base_cfg(), removed_label=removed_label, added_label=added_label, expected_head_sha=expected_head_sha, local_audit_runner_enabled=local_enabled, dispatch_event=dispatch_event, quiet_adds_trigger_events=quiet_adds_trigger_events, has_trigger_token=has_trigger_token, defer_retry_delays=defer_retry_delays, sleep_fn=lambda _d: None,
        fetch_pr=lambda _r, _n: _next(calls, pr_seq), fetch_labels=lambda _r, _n: [i["name"] for i in pr["labels"]], fetch_comments=lambda _r, _n: list(_next(c_calls, c_seq)), fetch_reviews=lambda _r, _n: list(reviews or []), fetch_commits=lambda _r, _n, _p: commits, fetch_check_runs=lambda _r, _s: list(check_runs or []), fetch_review_comments=lambda _r, _n, rid: list((review_comments or {}).get(rid, [])),
        attestation_cache=cache, add_labels_fn=lambda _r, _n, lbls, ext: added.append((tuple(lbls), ext)), remove_label_fn=lambda _r, _n, lbl: removed.append(lbl), dispatch_fn=lambda _r, ev, pl: dispatched.append((ev, pl)),
    )
    return res, added, removed, dispatched
class PrOpsTests(unittest.TestCase):
    def test_opened_dedup_delayed_label_and_app_token_fallback(self) -> None:
        cm = ("feat: work\n\nCODE_MOWER_BUILDER:antigravity",)
        res, added, removed, disp = _run_ops(action="opened", pr=_make_pr(), commits=cm)
        self.assertEqual((res.status, res.current_writer, res.added_labels, removed), ("ok", "antigravity", ("builder:antigravity", "needs-codex-audit", "needs-claude-audit"), []))
        self.assertEqual((added, disp), ([(("builder:antigravity", "needs-codex-audit", "needs-claude-audit"), False)], [("code-mower-local-review", {"pr_number": 42, "head_sha": SHA1})]))
        self.assertEqual(_run_ops(action="opened", pr=_make_pr(), commits=cm, quiet_adds_trigger_events=True)[3], [])
        self.assertEqual((_run_ops(action="opened", pr=_make_pr(), commits=cm, recheck_pr=_make_pr(state="closed"))[0].status, _run_ops(action="opened", pr=_make_pr(labels=("builder:antigravity",)), commits=cm, recheck_pr=_make_pr(labels=("builder:codex",)))[0].status), ("skipped", "skipped"))
        pr_lbl = _make_pr(labels=("builder:antigravity", "needs-codex-audit", "needs-claude-audit"))
        self.assertEqual(_run_ops(action="labeled", pr=pr_lbl, added_label="builder:antigravity", commits=cm)[3], [("code-mower-local-review", {"pr_number": 42, "head_sha": SHA1})])
        self.assertEqual(_run_ops(action="labeled", pr=pr_lbl, added_label="needs-codex-audit", commits=cm)[3], [("code-mower-local-review", {"pr_number": 42, "head_sha": SHA1, "lane": "codex"})])
        self.assertEqual(_run_ops(action="labeled", pr=_make_pr(labels=("builder:antigravity",)), added_label="needs-codex-audit", commits=cm)[3], [])
        self.assertEqual((_run_ops(action="labeled", pr=pr_lbl, added_label="needs-codex-audit", dispatch_event="custom-review", commits=cm)[3], _run_ops(action="synchronize", pr=pr_lbl, expected_head_sha=SHA2, commits=cm)[3]), ([("custom-review", {"pr_number": 42, "head_sha": SHA1})], []))
    def test_unlabeled_conflict_recovery_and_bot_neutral_branch_commit_trailers(self) -> None:
        res_c, a_c, r_c, d_c = _run_ops(action="synchronize", pr=_make_pr(labels=("builder:codex", "builder:claude", "codex-audit-done")))
        self.assertEqual((res_c.status, res_c.lineage_status, a_c, r_c, d_c), ("skipped_lineage", "conflict", [], ["codex-audit-done"], []))
        rec_pr = _make_pr(labels=("builder:codex", "needs-codex-audit"))
        res_u, _, rm_u, d_u = _run_ops(action="unlabeled", pr=rec_pr, removed_label="builder:claude")
        self.assertEqual((res_u.status, res_u.current_writer, res_u.added_labels, rm_u, d_u), ("ok", "codex", ("needs-claude-audit",), ["needs-codex-audit"], [("code-mower-local-review", {"pr_number": 42, "head_sha": SHA1, "lane": "claude"})]))
        self.assertEqual(_run_ops(action="unlabeled", pr=rec_pr, removed_label="needs-claude-audit")[0].status, "skipped")
        bot_pr = _make_pr(author="chatgpt-codex-connector[bot]", branch="fix/neutral")
        self.assertEqual(_run_ops(action="opened", pr=bot_pr, commits=("fix: patch\n\nCODE_MOWER_BUILDER:claude",))[0].lineage_status, "conflict")
        res_ok, _, _, d_ok = _run_ops(action="opened", pr=bot_pr, commits=("fix: patch\n\nCODE_MOWER_BUILDER:codex",))
        self.assertEqual((res_ok.status, res_ok.added_labels, d_ok), ("ok", ("builder:codex", "needs-claude-audit"), [("code-mower-local-review", {"pr_number": 42, "head_sha": SHA1, "lane": "claude"})]))
    def test_freshness_deferral_repair_actions_and_truncation(self) -> None:
        comment, pub_digest, base_run = _attested_pub_comment()
        pr = _make_pr(labels=("builder:antigravity", "codex-audit-done", "claude-audit-done"))
        res_def, _, rm_def, d_def = _run_ops(action="synchronize", pr=pr, comments=[comment], run_payload={**base_run, "status": "in_progress", "conclusion": None}, jobs_payload=[{"run_id": 9001, "name": "publish", "status": "completed", "conclusion": "success"}, {"run_id": 9001, "name": "reconcile", "status": "in_progress", "conclusion": None}])
        self.assertEqual((res_def.status, res_def.deferred_labels, rm_def, res_def.added_labels, d_def), ("deferred", ("codex-audit-done",), ["claude-audit-done"], ("needs-claude-audit",), [("code-mower-local-review", {"pr_number": 42, "head_sha": SHA1, "lane": "claude"})]))
        res_rev, _, rm_rev, _ = _run_ops(action="synchronize", pr=pr, comments=[comment], run_payload=[{**base_run, "status": "in_progress", "conclusion": None}, {**base_run, "status": "completed", "conclusion": "failure"}], defer_retry_delays=(0.0,))
        self.assertEqual((res_rev.status, res_rev.deferred_labels, sorted(rm_rev)), ("ok", (), ["claude-audit-done", "codex-audit-done"]))
        blk_c, blk_d, blk_run = _attested_pub_comment(verdict="BLOCKED", comment_id=7011)
        res_pdef, _, rm_pdef, _ = _run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "codex-audit-done")), comments=[comment, {**blk_c, "created_at": "2026-12-13T18:05:00Z", "updated_at": "2026-12-13T18:05:00Z"}], run_payload={**blk_run, "status": "in_progress", "conclusion": None})
        self.assertEqual((res_pdef.status, res_pdef.deferred_labels, rm_pdef), ("deferred", ("codex-audit-done",), []))
        res_rep, _, rm_rep, d_rep = _run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "codex-audit-done", "needs-codex-audit", "codex-audit-dispatch-pending")), comments=[blk_c], run_payload={**blk_run, "status": "completed", "conclusion": "success"}, jobs_payload=[{"run_id": 9001, "name": f"Local audit pr=42 comment=7011 digest={blk_d}", "status": "completed", "conclusion": "success"}])
        self.assertEqual((sorted(rm_rep), sorted(res_rep.added_labels), d_rep), (["codex-audit-dispatch-pending", "codex-audit-done", "needs-codex-audit"], ["codex-audit-blocked", "needs-claude-audit"], [("code-mower-local-review", {"pr_number": 42, "head_sha": SHA1, "lane": "claude"})]))
        self.assertNotIn("needs-codex-audit", _run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "codex-audit-done")), recheck_pr=_make_pr(labels=("builder:antigravity", "codex-audit-done", "needs-codex-audit")), comments=[blk_c], run_payload={**blk_run, "status": "completed", "conclusion": "success"}, jobs_payload=[{"run_id": 9001, "name": f"Local audit pr=42 comment=7011 digest={blk_d}", "status": "completed", "conclusion": "success"}])[2])
        self.assertEqual(_run_ops(action="labeled", pr=_make_pr(labels=("builder:antigravity", "codex-audit-done", "needs-codex-audit")), added_label="needs-codex-audit", comments=[blk_c], run_payload={**blk_run, "status": "completed", "conclusion": "success"}, jobs_payload=[{"run_id": 9001, "name": f"Local audit pr=42 comment=7011 digest={blk_d}", "status": "completed", "conclusion": "success"}])[1:], ([], [], [("code-mower-local-review", {"pr_number": 42, "head_sha": SHA1, "lane": "codex"})]))
        res_obs = _run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity",)), comments=[blk_c], recheck_comments=[], run_payload={**blk_run, "status": "completed", "conclusion": "success"}, jobs_payload=[{"run_id": 9001, "name": f"Local audit pr=42 comment=7011 digest={blk_d}", "status": "completed", "conclusion": "success"}])[0]
        self.assertEqual(("codex-audit-blocked" in res_obs.added_labels, "needs-codex-audit" in res_obs.added_labels), (False, True))
        direct_body = f"## Codex audit\nHead SHA: `{SHA1}`\nVerdict: `PASS`\n<!-- CODE_MOWER_AUDIT_RUN: run_id=9002 comment_id=7010 -->\n<!-- codex_audit_state: codex-audit-done -->"
        direct_body = direct_body.replace("comment_id=7010 -->", f"comment_id=7010 body_sha256={hashlib.sha256(direct_body.encode()).hexdigest()} -->")
        self.assertEqual(_run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "codex-audit-done")), comments=[{"id": 7010, "user": {"login": "github-actions[bot]"}, "body": direct_body, "created_at": "2026-12-13T18:01:00Z"}], run_payload={"id": 9002, "path": ".github/workflows/codex-audit.yml", "event": "pull_request_target", "head_sha": SHA1, "pull_requests": [{"number": 42, "head": {"sha": SHA1}}]})[2], [])
        for bad_c in ({"id": 7002, "user": {"login": "codex-audit-bot[bot]"}, "body": f"## Codex audit\nHead SHA: `{SHA1}`\n```md\nQuoted\n\n[Codex audit comment truncated to stay under GitHub's comment-size limit.]\n\n<!-- codex_audit_state: codex-audit-done -->", "created_at": "2026-12-13T18:01:00Z"}, {"id": 7004, "user": {"login": "codex-audit-bot[bot]"}, "body": f"## Codex audit\nHead SHA: `{SHA1}`\n```md\n" + ("x" * 52_000) + "\n\n[Claude audit comment truncated to stay under GitHub's comment-size limit.]\n\n<!-- codex_audit_state: codex-audit-done -->\n", "created_at": "2026-12-13T18:01:30Z"}):
            self.assertEqual(_run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "codex-audit-done")), comments=[bad_c])[2], ["codex-audit-done"])
        self.assertEqual(_run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "codex-audit-done")), comments=[{"id": 7003, "user": {"login": "codex-audit-bot[bot]"}, "body": f"## Codex audit\nHead SHA: `{SHA1}`\n```md\n" + ("x" * 52_000) + "\n\n[Codex audit comment truncated to stay under GitHub's comment-size limit.]\n\n<!-- codex_audit_state: codex-audit-done -->\n", "created_at": "2026-12-13T18:02:00Z"}])[2], [])
        res_race, a_race, rm_race, d_race = _run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "codex-audit-done")), comments=[], recheck_comments=[comment], run_payload={**base_run, "status": "completed", "conclusion": "success"}, jobs_payload=[{"run_id": 9001, "name": f"Local audit pr=42 comment=7001 digest={pub_digest}", "status": "completed", "conclusion": "success"}])
        self.assertEqual((res_race.status, rm_race, a_race, d_race), ("ok", [], [(("needs-claude-audit",), False)], [("code-mower-local-review", {"pr_number": 42, "head_sha": SHA1, "lane": "claude"})]))
    def test_check_run_manual_lane_pagination_closed_and_workflow_actionlint(self) -> None:
        cfg = _base_cfg()
        cfg["lanes"]["codex"]["labels"] = {"needs": "custom-codex-needs", "done": "custom-codex-done", "blocked": "custom-codex-blocked"}
        cfg["lanes"]["greptile"], cfg["lanes"]["muse_cli"]["merge_authority"], cfg["lanes"]["gitar"]["merge_authority"] = {"type": "audit", "driver": "saas_event", "provider": "greptile", "adapter": "greptile", "merge_authority": True, "events": ["check_run"], "labels": {"needs": "needs-greptile-audit", "done": "greptile-audit-done", "blocked": "greptile-audit-blocked"}}, True, True
        cfg["profiles"]["recommended"]["lanes"] = ["codex", "claude_audit", "greptile", "gitar", "muse_cli"]
        cr_ok = {"id": 1, "name": "Greptile Review", "head_sha": SHA1, "status": "completed", "conclusion": "success", "completed_at": "2026-12-13T18:00:00Z", "app": {"slug": "greptile-apps"}, "pull_requests": [{"number": 42}]}
        cr_cust_cfg = {**_base_cfg(), "lanes": {"cust": {"type": "audit", "driver": "saas_event", "provider": "custom", "merge_authority": True, "events": ["check_run"], "provider_config": {"bot_authors": ["cust-bot"], "check_run_names": ["Custom Audit"]}, "labels": {"needs": "needs-cust", "done": "cust-done", "blocked": "cust-blocked"}}}, "profiles": {"recommended": {"lanes": ["cust"]}}}
        self.assertEqual((_run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "greptile-audit-done")), cfg=cfg, check_runs=[cr_ok])[2], _run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "cust-done")), cfg=cr_cust_cfg, check_runs=[{**cr_ok, "name": "Custom Audit", "app": {"slug": "cust-bot"}}, {**cr_ok, "id": 2, "name": "Custom Audit", "app": {"slug": "cust-bot"}, "conclusion": "neutral", "completed_at": "2026-12-13T18:01:00Z"}])[2], _run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "codex-audit-done")), expected_head_sha="0" * 40)[1:]), ([], [], ([], ["codex-audit-done"], [])))
        self.assertEqual(_run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "greptile-audit-done")), cfg=cfg, check_runs=[{**cr_ok, "app": {"slug": "untrusted-app"}}])[2], ["greptile-audit-done"])
        gitar_c = {"id": 8, "user": {"login": "gitar-ai[bot]"}, "created_at": "2026-12-13T18:02:00Z", "body": f"<b>Code Review</b><kbd>Approved</kbd>\nReviewed {SHA1[:7]}"}
        self.assertEqual((_run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "gitar-audit-done")), cfg=cfg, comments=[gitar_c])[2], _run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "gitar-audit-done")), cfg=cfg, comments=[{**gitar_c, "body": f"<b>Code Review</b><kbd>Approved</kbd>\nReviewed 0000000\nSummary:\nmentions {SHA1[:7]}"}])[2]), ([], ["gitar-audit-done"]))
        newer_rev = {"id": 9, "state": "COMMENTED", "commit_id": SHA1, "submitted_at": "2026-12-13T18:05:00Z", "user": {"login": "greptile-apps[bot]"}, "body": None}
        res_ov, _, rm_ov, _ = _run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "greptile-audit-done")), cfg=cfg, check_runs=[cr_ok], reviews=[newer_rev], review_comments={9: [{"body": '<img alt="P1"> bug'}]})
        self.assertEqual((rm_ov, "greptile-audit-blocked" in res_ov.added_labels, "needs-muse-audit" in res_ov.added_labels), (["greptile-audit-done"], True, False))
        self.assertEqual(_run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "greptile-audit-blocked")), cfg=cfg, reviews=[{**newer_rev, "state": "DISMISSED"}], review_comments={9: [{"body": '<img alt="P1"> bug'}]})[2], ["greptile-audit-blocked"])
        res_ext, a_ext, rm_ext, _ = _run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "needs-greptile-audit")), cfg=cfg)
        res_notrig, a_notrig, rm_notrig, _ = _run_ops(action="synchronize", pr=_make_pr(labels=("builder:antigravity", "needs-greptile-audit")), cfg=cfg, has_trigger_token=False)
        res_new_notrig, a_new_notrig, _, _ = _run_ops(action="opened", pr=_make_pr(labels=("builder:antigravity",)), cfg={**cfg, "lanes": {**cfg["lanes"], "ext": {"type": "audit", "driver": "api_model", "provider": "ext", "merge_authority": True, "labels": {"needs": "needs-ext-audit", "done": "ext-audit-done", "blocked": "ext-audit-blocked"}}}, "profiles": {"recommended": {"lanes": ["ext"]}}}, has_trigger_token=False)
        self.assertEqual((res_ext.status, rm_ext, (("needs-greptile-audit",), True) in a_ext, res_notrig.status, rm_notrig, "needs-greptile-audit" in res_notrig.deferred_labels, any(ext for _, ext in a_notrig), res_new_notrig.status, res_new_notrig.deferred_labels, a_new_notrig), ("ok", ["needs-greptile-audit"], True, "deferred", [], True, False, "deferred", ("needs-ext-audit",), []))
        with mock.patch.object(lib, "github_request_with_fallback", side_effect=[{"total_count": 101, "check_runs": [{"id": i} for i in range(100)]}, {"total_count": 101, "check_runs": [{"id": 100}]}]):
            self.assertEqual(len(pr_ops._fetch_paginated(f"/repos/{REPO}/commits/{SHA1}/check-runs", tokens=(), key="check_runs")), 101)
        res_cl, a_cl, rm_cl, d_cl = _run_ops(action="synchronize", pr=_make_pr(state="closed", head_repo=None, labels=("builder:antigravity", "custom-codex-done", "needs-claude-audit", "gitar-audit-done")), cfg=cfg)
        self.assertEqual((res_cl.status, a_cl, sorted(rm_cl), d_cl, _run_ops(action="opened", pr=_make_pr(head_repo="external/fork"))[0].status, _run_ops(action="closed", pr=_make_pr(state="closed", labels=("needs-claude-audit",)), cfg=cfg, recheck_pr=_make_pr(state="open"))[:3:2]), ("ok", [], ["custom-codex-done", "gitar-audit-done", "needs-claude-audit"], [], "skipped", (pr_ops.PrOpsResult("skipped", REPO, 42, SHA1, "closed", reason="PR reopened before close cleanup"), [])))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / "code-mower.yml").write_text("version: 1\n", encoding="utf-8"); (root / "link.yml").symlink_to(root / "code-mower.yml")  # noqa: E702
            for bad in ("../escape.yml", "link.yml"):
                self.assertRaises(ValueError, pr_ops.resolve_safe_config_path, bad, caller_root=root)
            [self.assertRaises(ValueError, pr_ops.render_pr_ops_caller_workflow, **kw) for kw in ({"reusable_ref": "main"}, {"reusable_ref": "v1.12.0", "config_path": "${{ secrets.X }}/code-mower.yml"})]
            rendered_text = pr_ops.render_pr_ops_caller_workflow(reusable_ref="v1.12.0", runner_enabled_var="CUSTOM_RUNNER_ON")
            self.assertIn("vars.CUSTOM_RUNNER_ON", rendered_text); self.assertNotIn("secrets: inherit", rendered_text)  # noqa: E702
            rendered = root / "code-mower-pr-ops.yml"; rendered.write_text(rendered_text, encoding="utf-8")  # noqa: E702
            parsed_caller = yaml.safe_load(rendered_text)
            self.assertEqual(parsed_caller["jobs"]["pr-ops"]["with"]["runtime_ref"], "v1.12.0"); self.assertTrue(parsed_caller["jobs"]["pr-ops"]["uses"].endswith("/code-mower-pr-ops-reusable.yml@v1.12.0"))  # noqa: E702
            lint_targets = [rendered]
            if (reusable := ROOT / ".github/workflows/code-mower-pr-ops-reusable.yml").is_file():
                parsed_wf = yaml.safe_load(reusable.read_text(encoding="utf-8"))
                self.assertTrue((parsed_wf.get("on") or parsed_wf[True])["workflow_call"]["inputs"]["runtime_ref"]["required"]); self.assertIn("-{0}-{1}", str(parsed_wf["jobs"]["pr-ops"]["concurrency"]["group"]))  # noqa: E702
                lint_targets.append(reusable)
            if actionlint_bin := shutil.which("actionlint"):
                for wf in lint_targets:
                    proc = subprocess.run([actionlint_bin, str(wf)], capture_output=True, text=True, check=False); self.assertEqual(proc.returncode, 0, f"{wf}: {proc.stdout}\n{proc.stderr}")  # noqa: E702

    def test_main_comment_fetch_retries_transient_drift_once_and_fails_closed_on_persistent_drift(self) -> None:
        pr = _make_pr(labels=("builder:antigravity",))
        c1 = [{"id": 1, "body": "initial", "user": {"login": "octocat"}}]
        c2 = c1 + [{"id": 2, "body": "concurrent", "user": {"login": "octocat"}}]
        cfg_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cfg_tmp.cleanup)
        cfg_path = write_dogfood_config(Path(cfg_tmp.name))
        argv = ["--repo", REPO, "--pr", "42", "--event-action", "opened", "--config", str(cfg_path), "--dry-run"]
        env = {"GITHUB_TOKEN": "tok"}
        for name, snaps, expected_rc in (
            ("transient_recovers", [c1, c2, c2, c2], 0),
            ("persistent_fails_closed", [c1, c2, c1, c2], 1),
        ):
            with self.subTest(case=name):
                idx = [0]

                def _gh_req(method, path, _snaps=snaps, _idx=idx, **_kw):
                    self.assertEqual(method, "GET")
                    if "/comments?" in path:
                        cur = _snaps[min(_idx[0], len(_snaps) - 1)]
                        _idx[0] += 1
                        return lib.GitHubCommentPage(cur, len(str(cur).encode("utf-8")))
                    return []

                with mock.patch.dict("os.environ", env, clear=False), \
                     mock.patch.object(lib, "fetch_pull_request", return_value=pr), \
                     mock.patch.object(lib, "fetch_issue_labels", return_value=["builder:antigravity"]), \
                     mock.patch.object(lib, "fetch_pr_commit_messages", return_value=("feat: x\n\nCODE_MOWER_BUILDER:antigravity",)), \
                     mock.patch.object(lib, "github_request_with_fallback", side_effect=_gh_req), \
                     mock.patch("time.sleep") as mock_sleep:
                    rc = pr_ops.main(argv)
                self.assertEqual(rc, expected_rc)
                mock_sleep.assert_called_once_with(0.5)
if __name__ == "__main__":
    unittest.main()
