from __future__ import annotations

import base64
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from unittest import mock

from code_mower import audit_findings, audit_publication, cli, stats

NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
SHA1, SHA2, SHA3 = "a" * 40, "b" * 40, "c" * 40
MSHA1, MSHA2, MSHA3, MSHA4 = "1" * 40, "2" * 40, "3" * 40, "4" * 40


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _pub(*, pr: int, sha: str, lane: str, verdict: str, ts: datetime, cid: int = 1, author: str = "github-actions[bot]", repo_id: int = 100, findings: list[dict[str, object]] | None = None, truncated: bool | None = None) -> dict[str, object]:
    payload: dict[str, object] = {"schema": audit_publication.SCHEMA, "repository_id": repo_id, "pr_number": pr, "head_sha_start": sha, "head_sha_end": sha, "lane": lane, "verdict": verdict, "created_at": int(ts.timestamp()), "source_run_id": 10, "source_run_attempt": 1, "source_job_id": 20}
    if findings is not None:
        payload["findings"] = findings
    if truncated is not None:
        payload["findings_truncated"] = truncated
    body = f"Audit\n{audit_publication.MARKER}{audit_publication.canonical(payload)} -->\n{audit_publication.trailer(payload)}\n"
    return {"id": cid, "user": {"login": author}, "body": body, "created_at": _iso(ts)}


def _marker(*, sha: str, lane: str, verdict: str, ts: datetime, findings: list[dict[str, object]], cid: int = 2, author: str = "codex-audit-bot[bot]", schema: object = "code_mower.auditFindings.v1") -> dict[str, object]:
    blob = base64.urlsafe_b64encode(json.dumps({"schema": schema, "lane": lane, "head_sha": sha, "findings": findings}).encode("utf-8")).decode("ascii").rstrip("=")
    slug, state = lane.replace("_", "-"), ("done" if verdict == "PASS" else "blocked")
    return {"id": cid, "user": {"login": author}, "body": f"Head SHA: `{sha}`\n<!-- CODE_MOWER_AUDIT_FINDINGS: {blob} -->\n<!-- {lane.upper()}_AUDIT_STATE: {slug}-audit-{state} -->\n", "created_at": _iso(ts)}


def _state(*, sha: str, lane: str, verdict: str, ts: datetime, cid: int = 3, author: str = "antigravity-audit-bot[bot]") -> dict[str, object]:
    slug, state = lane.replace("_", "-"), ("done" if verdict == "PASS" else "blocked")
    return {"id": cid, "user": {"login": author}, "body": f"Head SHA: `{sha}`\n<!-- {lane.upper()}_AUDIT_STATE: {slug}-audit-{state} -->\n", "created_at": _iso(ts)}


class StatsRoiComputationTests(unittest.TestCase):
    def test_zero_prs_returns_clean_empty_telemetry(self) -> None:
        res = stats.compute_repo_stats([], comments_by_pr={}, now=NOW)
        self.assertEqual((res["schema"], res["total_prs"], res["merged_prs"], res["audited_prs"]), (stats.SCHEMA, 0, 0, 0))
        for key in ("audited_pr_coverage", "median_open_to_merge_seconds", "median_open_to_merge_hours", "round_1_pass_rate", "confirmed_p0_p1_per_kloc", "post_merge_revert_hotfix_rate"):
            self.assertIsNone(res[key], key)

    def test_latency_round1_coverage_and_spoof_rejection(self) -> None:
        t0 = NOW - timedelta(days=5)
        prs = [
            {"number": 1, "created_at": _iso(t0), "merged_at": _iso(t0 + timedelta(hours=2)), "additions": 60, "deletions": 40},
            {"number": 2, "created_at": _iso(t0), "merged_at": _iso(t0 + timedelta(hours=6)), "additions": 200, "deletions": 0},
            {"number": 3, "created_at": _iso(t0), "merged_at": None, "additions": 50, "deletions": 0},
            {"number": 4, "created_at": _iso(t0), "merged_at": _iso(t0 + timedelta(hours=10)), "additions": 300, "deletions": 0},
        ]
        comments = {
            1: [
                _pub(pr=1, sha=SHA1, lane="claude", verdict="PASS", ts=t0 + timedelta(minutes=20), cid=11),
                _marker(sha=SHA1, lane="codex", verdict="PASS", ts=t0 + timedelta(minutes=10), findings=[], cid=10),
                _pub(pr=1, sha=SHA1, lane="codex", verdict="BLOCKED", ts=t0 + timedelta(minutes=15), cid=12, author="random-user"),
                _marker(sha=SHA1, lane="codex", verdict="BLOCKED", ts=t0 + timedelta(minutes=16), findings=[], cid=13, author="claude-audit-bot[bot]"),
                _marker(sha=SHA1, lane="codex", verdict="BLOCKED", ts=t0 + timedelta(minutes=17), findings=[], cid=14, schema=["unhashable"]),
            ],
            2: [_pub(pr=2, sha=SHA1, lane="claude", verdict="PASS", ts=t0 + timedelta(minutes=10), cid=20), _pub(pr=2, sha=SHA1, lane="codex", verdict="BLOCKED", ts=t0 + timedelta(minutes=12), cid=21, findings=[]), _pub(pr=2, sha=SHA2, lane="codex", verdict="PASS", ts=t0 + timedelta(hours=1), cid=22)],
            3: [_pub(pr=1, sha=SHA1, lane="claude", verdict="PASS", ts=t0 + timedelta(minutes=5), cid=30), _pub(pr=3, sha=SHA1, lane="claude", verdict="PASS", ts=t0 + timedelta(minutes=6), cid=31, repo_id=999)],
            4: [_state(sha=SHA1, lane="antigravity_cli", verdict="PASS", ts=t0 + timedelta(minutes=15), cid=40)],
        }
        res = stats.compute_repo_stats(prs, comments_by_pr=comments, now=NOW, repository_id=100)
        self.assertEqual((res["total_prs"], res["merged_prs"], res["audited_prs"], res["audited_pr_coverage"]), (4, 3, 3, 0.75))
        self.assertEqual((res["median_open_to_merge_hours"], res["median_open_to_merge_seconds"]), (6.0, 21600.0))
        self.assertEqual((res["round_1_passed_prs"], res["round_1_pass_rate"], res["audited_changed_loc"]), (2, 0.6667, 600))

    def test_confirmed_p0_p1_dedup_chronology_and_metadata_only_safety(self) -> None:
        t0 = NOW - timedelta(days=3)
        prs = [{"number": 10, "created_at": _iso(t0), "merged_at": _iso(t0 + timedelta(hours=4)), "additions": 400, "deletions": 100}, {"number": 11, "created_at": _iso(t0), "merged_at": _iso(t0 + timedelta(hours=2)), "additions": 500, "deletions": 0}]
        f_p0 = {"finding_id": "codex:1111aaaa", "severity": "P0", "file": "src/a.py", "line": 12, "title": "SQL injection"}
        f_fb = {"finding_id": "F1", "severity": "P1", "file": "src/b.py", "line": 44, "title": "Auth bypass"}
        f_r2 = {"finding_id": "F1", "severity": "P1", "file": "src/c.py", "line": 9, "title": "Race condition"}
        f_p2 = {"finding_id": "codex:3333cccc", "severity": "P2", "file": "src/d.py", "line": 5, "title": "Minor lint"}
        comments = {
            10: [_marker(sha=SHA1, lane="codex", verdict="BLOCKED", ts=t0 + timedelta(hours=1), findings=[f_p0, f_fb, f_p2], cid=1), _marker(sha=SHA2, lane="codex", verdict="BLOCKED", ts=t0 + timedelta(hours=2), findings=[f_p0, f_fb, f_r2], cid=2), _marker(sha=SHA3, lane="codex", verdict="PASS", ts=t0 + timedelta(hours=3), findings=[], cid=3)],
            11: [_pub(pr=11, sha=SHA1, lane="claude", verdict="BLOCKED", ts=t0 + timedelta(hours=1), cid=4, findings=[{"finding_id": "claude:4444dddd", "severity": "P1", "file": "src/e.py", "line": 7, "title": "Null deref"}])],
        }
        res = stats.compute_repo_stats(prs, comments_by_pr=comments, now=NOW)
        self.assertEqual((res["total_p0_p1_reported"], res["confirmed_p0_p1_count"], res["audited_changed_loc"], res["confirmed_p0_p1_per_kloc"], res["findings_coverage_complete"]), (4, 3, 1000, 3.0, True))
        # Truncated findings and metadata-only blocked PRs must not report misleading 0.0 / kLOC
        meta_only = stats.compute_repo_stats([{"number": 12, "created_at": _iso(t0), "merged_at": _iso(t0 + timedelta(hours=2)), "additions": 200, "deletions": 0}], comments_by_pr={12: [_pub(pr=12, sha=SHA1, lane="claude", verdict="BLOCKED", ts=t0 + timedelta(minutes=10), findings=[], truncated=True), _pub(pr=12, sha=SHA2, lane="claude", verdict="PASS", ts=t0 + timedelta(hours=1))]}, now=NOW)
        self.assertIsNone(meta_only["confirmed_p0_p1_per_kloc"])
        self.assertFalse(meta_only["findings_coverage_complete"])
        # Legacy P2-only blocked comment + unmerged/post-merge unobservable comments don't poison completeness; missing legacy P0/P1 bullets DO
        p2_only = stats.compute_repo_stats([{"number": 14, "created_at": _iso(t0), "merged_at": _iso(t0 + timedelta(hours=2)), "additions": 100, "deletions": 0}, {"number": 15, "created_at": _iso(t0), "merged_at": None, "additions": 900, "deletions": 0}], comments_by_pr={14: [{"id": 5, "user": {"login": "claude-audit-bot[bot]"}, "body": f"Head SHA: `{SHA1}`\nFindings: P0=0, P1=0, P2=1, P3=0\n<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->\n", "created_at": _iso(t0 + timedelta(minutes=10))}, _pub(pr=14, sha=SHA2, lane="claude", verdict="PASS", ts=t0 + timedelta(hours=1)), _pub(pr=14, sha=SHA3, lane="claude", verdict="BLOCKED", ts=t0 + timedelta(hours=3))], 15: [_pub(pr=15, sha=SHA1, lane="claude", verdict="BLOCKED", ts=t0 + timedelta(minutes=10))]}, now=NOW)
        self.assertEqual((p2_only["audited_changed_loc"], p2_only["findings_coverage_complete"], p2_only["confirmed_p0_p1_per_kloc"]), (100, True, 0.0))
        missing_p0 = stats.compute_repo_stats([{"number": 16, "created_at": _iso(t0), "merged_at": _iso(t0 + timedelta(hours=2)), "additions": 100, "deletions": 0}], comments_by_pr={16: [{"id": 6, "user": {"login": "claude-audit-bot[bot]"}, "body": f"Head SHA: `{SHA1}`\nFindings: P0=1, P1=0, P2=0, P3=0\n<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->\n", "created_at": _iso(t0 + timedelta(minutes=10))}, _pub(pr=16, sha=SHA2, lane="claude", verdict="PASS", ts=t0 + timedelta(hours=1))]}, now=NOW)
        self.assertEqual((missing_p0["findings_coverage_complete"], missing_p0["confirmed_p0_p1_per_kloc"]), (False, None))
        # Late BLOCKED comment on SHA1 after SHA2 PASS must override latest pre-merge verdict
        late_blk = stats.compute_repo_stats([{"number": 13, "created_at": _iso(t0), "merged_at": _iso(t0 + timedelta(hours=4)), "additions": 100, "deletions": 0}], comments_by_pr={13: [_marker(sha=SHA1, lane="codex", verdict="BLOCKED", ts=t0 + timedelta(hours=1), findings=[f_p0], cid=1), _marker(sha=SHA2, lane="codex", verdict="PASS", ts=t0 + timedelta(hours=2), findings=[], cid=2), _marker(sha=SHA1, lane="codex", verdict="BLOCKED", ts=t0 + timedelta(hours=3), findings=[f_p0], cid=3)]}, now=NOW)
        self.assertEqual(late_blk["confirmed_p0_p1_count"], 0)

    def test_post_merge_revert_hotfix_mature_window_and_truncation(self) -> None:
        m_old, m_recent = NOW - timedelta(days=20), NOW - timedelta(days=5)
        prs = [
            {"number": 10, "title": "Add billing cache", "created_at": _iso(m_old - timedelta(hours=2)), "merged_at": _iso(m_old), "merge_commit_sha": MSHA1},
            {"number": 11, "title": "Tune retry backoff", "created_at": _iso(m_old - timedelta(hours=2)), "merged_at": _iso(m_old), "merge_commit_sha": MSHA2},
            {"number": 12, "title": "Refactor token parser", "created_at": _iso(m_old - timedelta(hours=2)), "merged_at": _iso(m_old), "merge_commit_sha": MSHA3},
            {"number": 13, "title": "Optimize queue worker", "created_at": _iso(m_old - timedelta(hours=2)), "merged_at": _iso(m_old), "merge_commit_sha": MSHA4},
            {"number": 14, "title": "Stable feature", "created_at": _iso(m_old - timedelta(hours=2)), "merged_at": _iso(m_old), "merge_commit_sha": "5" * 40},
            {"number": 15, "title": "Too recent PR", "created_at": _iso(m_recent - timedelta(hours=1)), "merged_at": _iso(m_recent), "merge_commit_sha": "6" * 40},
            {"number": 20, "title": "hotfix: fix crash from #11", "created_at": _iso(m_old + timedelta(days=2)), "merged_at": _iso(m_old + timedelta(days=2))},
            {"number": 21, "title": 'Revert "Refactor token parser"', "created_at": _iso(m_old + timedelta(days=3)), "merged_at": _iso(m_old + timedelta(days=3))},
            {"number": 22, "title": f"hotfix(queue): repair {MSHA4[:10]}", "created_at": _iso(m_old + timedelta(days=4)), "merged_at": _iso(m_old + timedelta(days=4))},
            {"number": 23, "title": "hotfix: unrelated #140", "body": f'Please do not Revert "Stable feature"\n> #14 This reverts commit {"5" * 40}.\n```\nThis reverts commit {"5" * 40}.\n```\n~~~text\n#14 {"5" * 40}\n~~~\n    This reverts commit {"5" * 40}.', "created_at": _iso(m_old + timedelta(days=2)), "merged_at": _iso(m_old + timedelta(days=2))},
            {"number": 24, "title": "hotfix: abandoned fix for #14", "created_at": _iso(m_old + timedelta(days=2)), "merged_at": None},
        ]
        commits = [
            {"sha": "e" * 40, "commit": {"message": f"Roll back billing\n\nThis reverts commit {MSHA1},\nreversing changes made to {'5' * 40}.", "committer": {"date": _iso(m_old + timedelta(days=5))}}},
            {"sha": "a" * 40, "commit": {"message": "hotfix: direct commit patch for #14", "committer": {"date": _iso(m_old + timedelta(days=1))}}},
            {"sha": "f" * 40, "commit": {"message": 'Revert "Stable feature"', "committer": {"date": _iso(m_old + timedelta(days=15))}}},
            {"sha": "9" * 40, "commit": {"message": 'Revert "Too recent PR"', "committer": {"date": _iso(m_recent + timedelta(days=1))}}},
        ]
        res = stats.compute_repo_stats(prs, comments_by_pr={}, default_branch_commits=commits, now=NOW)
        self.assertEqual((res["mature_merged_prs"], res["reverted_or_hotfixed_prs"], res["post_merge_revert_hotfix_rate"]), (9, 5, round(5 / 9, 4)))
        incidental = stats.compute_repo_stats([prs[0], prs[4], prs[9]], comments_by_pr={}, default_branch_commits=[commits[0]], now=NOW)
        self.assertEqual((incidental["mature_merged_prs"], incidental["reverted_or_hotfixed_prs"]), (3, 1))
        trunc = stats.compute_repo_stats(prs, comments_by_pr={}, default_branch_commits=commits, now=NOW, commits_truncated=True)
        self.assertIsNone(trunc["post_merge_revert_hotfix_rate"])
        self.assertTrue(trunc["commits_truncated"])


class StatsFetcherAndCliTests(unittest.TestCase):
    def _mock_gh(self, *, rest_comments: bool = False) -> tuple[list[list[str]], object]:
        calls: list[list[str]] = []
        t_merge = NOW - timedelta(days=16)
        pub = _pub(pr=7, sha=SHA1, lane="claude", verdict="PASS", ts=t_merge - timedelta(minutes=10))

        def runner(args: list[str]) -> object:
            calls.append(list(args))
            if args[0] == "graphql":
                return {"data": {"repository": {"databaseId": 100, "pullRequests": {"pageInfo": None if rest_comments else {"hasNextPage": False, "endCursor": None}, "nodes": [{"number": 7, "title": "SECRET_TITLE_DO_NOT_LEAK", "body": "SECRET_BODY_PROSE", "state": "MERGED", "createdAt": _iso(t_merge - timedelta(hours=3)), "mergedAt": _iso(t_merge), "updatedAt": _iso(t_merge), "additions": 120, "deletions": 80, "mergeCommit": {"oid": MSHA1}, "comments": {"pageInfo": {"hasNextPage": rest_comments}, "nodes": [] if rest_comments else [{"fullDatabaseId": "7875378856", "author": {"__typename": "Bot", "login": "github-actions"}, "body": pub["body"], "createdAt": pub["created_at"], "updatedAt": pub["created_at"]}]}}]}}}}
            if args[-1].startswith("repos/acme/demo/issues/7/comments"):
                return [[pub]]
            if args[0].startswith("repos/acme/demo/commits?"):
                return [{"sha": "e" * 40, "commit": {"message": "SECRET_COMMIT_MSG", "committer": {"date": _iso(t_merge + timedelta(days=1))}}}]
            raise AssertionError(f"unexpected gh api call: {args}")

        return calls, runner

    def test_cli_json_markdown_text_rest_fallback_and_privacy_safety(self) -> None:
        for flag, rest in (("--json", False), ("--markdown", False), (None, True)):
            calls, runner = self._mock_gh(rest_comments=rest)
            argv = ["--repo", "acme/demo", "--since", "30", "--last", "20"] + ([flag] if flag else [])
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                rc = stats.main(argv, gh_api=runner, now=NOW)
            self.assertEqual(rc, 0, err.getvalue())
            text = out.getvalue()
            for secret in ("SECRET_TITLE_DO_NOT_LEAK", "SECRET_BODY_PROSE", "SECRET_COMMIT_MSG"):
                self.assertNotIn(secret, text)
            if flag == "--json":
                payload = json.loads(text)
                self.assertEqual((payload["schema"], payload["repo"], payload["round_1_pass_rate"], payload["median_open_to_merge_hours"]), (stats.SCHEMA, "acme/demo", 1.0, 3.0))
            elif flag == "--markdown":
                self.assertIn("| Metric | Value | Detail |", text)
            else:
                self.assertIn("Code Mower ROI stats — acme/demo", text)
                self.assertEqual(len(calls), 3)

    def test_cli_infers_repo_handles_errors_and_cli_dispatch(self) -> None:
        _, runner = self._mock_gh()
        self.assertEqual(stats.fetch_repo_pr_history("acme/demo", gh_api=runner, now=NOW)["comments_by_pr"][7][0]["id"], 7875378856)
        with mock.patch.object(stats, "_infer_repo_slug", return_value="acme/demo"), redirect_stdout(StringIO()) as out:
            self.assertEqual(stats.main(["--json"], gh_api=runner, now=NOW), 0)
        self.assertEqual(json.loads(out.getvalue())["repo"], "acme/demo")
        for url in ("git@github.com:Acme/Demo.git", "git@GitHub.com:/Acme/Demo/", "https://x-access-token@github.com/Acme/Demo.git", "HTTPS://GitHub.com/acme/demo/", "ssh://git@github.com/acme/demo.git"):
            proc = stats.subprocess.CompletedProcess(["git"], 0, f"{url}\n", "")
            self.assertEqual(stats._infer_repo_slug(git_runner=mock.Mock(return_value=proc)), "acme/demo")
        for bad_url in ("https://gitlab.com/acme/demo.git", "https://github.com:8443/acme/demo.git", "ssh://other@github.com/acme/demo.git", "https://github.com/acme/demo/extra", r"https://evil.example\@github.com/acme/demo.git", "https://[bad/acme/demo"):
            proc = stats.subprocess.CompletedProcess(["git"], 0, f"{bad_url}\n", "")
            self.assertRaises(stats.StatsError, stats._infer_repo_slug, git_runner=mock.Mock(return_value=proc))
        with mock.patch.object(stats.subprocess, "run", return_value=stats.subprocess.CompletedProcess(["git"], 1, "", "no origin")), redirect_stdout(StringIO()) as out:
            self.assertEqual(stats.main(["--json"], gh_api=runner, now=NOW), 1)
        self.assertEqual(json.loads(out.getvalue())["error"], "INVALID_INPUT")

        with redirect_stdout(StringIO()) as out:
            self.assertEqual(stats.main(["--repo", "../bad", "--json"], gh_api=runner, now=NOW), 1)
        self.assertEqual(json.loads(out.getvalue())["error"], "INVALID_INPUT")

        def failing_gh(_args: list[str]) -> object:
            raise audit_findings.AuditFindingsError("GH_TIMEOUT", "gh api request timed out")

        with redirect_stderr(StringIO()) as err:
            self.assertEqual(stats.main(["--repo", "acme/demo"], gh_api=failing_gh, now=NOW), 1)
        self.assertIn("GH_TIMEOUT", err.getvalue())
        self.assertIn("stats", cli.COMMAND_HANDLERS)
        self.assertTrue(cli.COMMAND_DESCRIPTIONS["stats"].strip())


if __name__ == "__main__":
    unittest.main()
