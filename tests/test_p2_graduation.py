"""Unit tests for fail-closed P2-cap graduation executor and follow-up issue writer (#1252)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from typing import Sequence

from code_mower import file_locks, p2_cap, p2_graduation

HEAD_SHA, HEAD_SHA_2, REPO, BOT = "abcdef1234567890abcdef1234567890abcdef12", "1234567890abcdef1234567890abcdef12345678", "codemower-ai/code-mower", ("github-actions[bot]",)


class FakeGraduationIO:
    def __init__(self, *, open_issue: int | None = None, comments: dict[int, list[str | p2_graduation.FollowupIssueComment]] | None = None, issues: dict[int, p2_graduation.FollowupIssueInfo] | None = None, next_issue: int = 500, race_open_issue: int | None = None, race_comment: p2_graduation.FollowupIssueComment | None = None) -> None:
        self.open_issue, self.next_issue, self.race_open_issue, self.race_comment = open_issue, next_issue, race_open_issue, race_comment
        self.comments: dict[int, list[str | p2_graduation.FollowupIssueComment]] = {k: list(v) for k, v in (comments or {}).items()}
        self.issues, self.closed, self.deleted, self.calls, self.next_cid = dict(issues or {}), [], [], [], 1000

    def find_open_followup_issue(self, repo: str, *, label: str) -> int | None:
        self.calls.append(("find", (repo, label)))
        return self.open_issue

    def get_issue(self, repo: str, issue_number: int) -> p2_graduation.FollowupIssueInfo | None:
        self.calls.append(("get", (repo, issue_number)))
        return self.issues.get(issue_number)

    def create_followup_issue(self, repo: str, *, title: str, body: str, label: str) -> int:
        self.calls.append(("create", (repo, title, label)))
        num, self.next_issue = self.next_issue, self.next_issue + 1
        self.issues[num] = p2_graduation.FollowupIssueInfo(num, "open", False)
        self.open_issue = self.race_open_issue if self.race_open_issue is not None else num
        self.comments.setdefault(num, [])
        return num

    def close_issue(self, repo: str, issue_number: int, *, comment: str = "") -> None:
        self.calls.append(("close", (repo, issue_number)))
        self.closed.append((issue_number, comment))

    def list_issue_comments(self, repo: str, issue_number: int) -> Sequence[str | p2_graduation.FollowupIssueComment]:
        self.calls.append(("list", (repo, issue_number)))
        return tuple(self.comments.get(issue_number, ()))

    def post_issue_comment(self, repo: str, issue_number: int, body: str) -> int:
        self.calls.append(("comment", (repo, issue_number, body)))
        if self.race_comment is not None:
            self.comments.setdefault(issue_number, []).append(self.race_comment)
            self.race_comment = None
        cid, self.next_cid = self.next_cid, self.next_cid + 1
        self.comments.setdefault(issue_number, []).append(p2_graduation.FollowupIssueComment(body=body, author="github-actions[bot]", comment_id=cid))
        return cid

    def delete_issue_comment(self, repo: str, comment_id: int) -> None:
        self.calls.append(("delete_comment", (repo, comment_id)))
        self.deleted.append(comment_id)
        for items in self.comments.values():
            items[:] = [c for c in items if not (isinstance(c, p2_graduation.FollowupIssueComment) and c.comment_id == comment_id)]


def _eval(*, eligible: bool = True, reason: str = "p2_round_limit_reached", counted: int = 6, limit: int | None = 6, require_owner: bool = False, remaining: tuple[str, ...] = ("codex:00000006", "codex:00000007"), resolved: int = 5, head_sha: str = HEAD_SHA) -> p2_cap.P2CapEvaluation:
    return p2_cap.P2CapEvaluation(eligible, reason, counted, limit, require_owner, remaining, resolved, head_sha)


class P2GraduationExecutorTests(unittest.TestCase):
    def test_auto_create_issue_and_trusted_deduplication(self) -> None:
        io = FakeGraduationIO(open_issue=None, next_issue=701)
        findings = (p2_cap.P2FollowupFinding("codex:00000006", "src/app.py", 42, "edge | case", "codex"),)
        res1 = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA.upper(), followup_issue_config="auto", io=io, findings=findings, trusted_authors=BOT)
        self.assertEqual((res1.action, res1.gate_state, res1.followup_issue_ref, res1.created_issue, res1.reused_comment, [c[0] for c in io.calls]), ("graduated", "success", f"{REPO}#701", True, False, ["find", "create", "find", "comment", "list"]))
        self.assertLessEqual(len(res1.gate_description), 140)
        marker = [ln for ln in res1.graduation_comment_body.splitlines() if ln.startswith(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX)][0]
        self.assertEqual(json.loads(marker[len(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX) : -len(" -->")].strip()), {"counted_rounds": 6, "followup_issue": f"{REPO}#701", "head_sha": HEAD_SHA, "limit": 6, "pr_number": 1252, "remaining_finding_ids": ["codex:00000006", "codex:00000007"]})
        posted = io.comments[701][0].body if isinstance(io.comments[701][0], p2_graduation.FollowupIssueComment) else io.comments[701][0]
        self.assertTrue("| `codex:00000006` | codex | `src/app.py:42` | edge / case |" in posted and "`codex:00000007`" in posted)
        res2 = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io, findings=findings, trusted_authors=BOT)
        res_unverified = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io, trusted_authors=None)
        res3 = p2_graduation.execute_p2_graduation(_eval(head_sha=HEAD_SHA_2), repo=REPO, pr_number=1252, head_sha=HEAD_SHA_2, followup_issue_config="auto", io=io, trusted_authors=BOT)
        self.assertEqual((res2.created_issue, res2.reused_comment, res_unverified.reused_comment, res3.reused_comment, len(io.comments[701])), (False, True, False, False, 3))

    def test_spoofed_comment_race_convergence_pinned_validation_and_locking(self) -> None:
        marker = p2_graduation.format_p2_followup_entry_marker(pr_number=1252, head_sha=HEAD_SHA, remaining_finding_ids=("codex:00000006", "codex:00000007"))
        spoofed = [p2_graduation.FollowupIssueComment(f"- `codex:00000006`\n- `codex:00000007`\n{marker}", "untrusted-user"), p2_graduation.FollowupIssueComment(f"- `codex:00000006`\n{marker}", "github-actions[bot]")]
        io_auto = FakeGraduationIO(open_issue=88, comments={88: spoofed})
        res_auto = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io_auto, trusted_authors=BOT)
        self.assertEqual((res_auto.reused_comment, len(io_auto.comments[88])), (False, 3))

        valid_comment = p2_graduation.FollowupIssueComment(f"- `codex:00000006`\n- `codex:00000007`\n{marker}", "github-actions[bot]", 900)
        io_race = FakeGraduationIO(open_issue=None, next_issue=501, race_open_issue=500, comments={500: [valid_comment]})
        res_race = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io_race, trusted_authors=BOT)
        self.assertEqual((res_race.followup_issue_ref, res_race.created_issue, res_race.reused_comment, len(io_race.comments[500]), io_race.closed[0][0]), (f"{REPO}#500", False, True, 1, 501))
        # Cross-runner comment race: lower-ID trusted comment wins; higher-ID duplicate is deleted.
        io_crace = FakeGraduationIO(open_issue=88, comments={88: []}, race_comment=valid_comment)
        res_crace = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io_crace, trusted_authors=BOT)
        self.assertEqual((res_crace.reused_comment, io_crace.deleted, len(io_crace.comments[88])), (True, [1000], 1))

        io_pin = FakeGraduationIO(issues={42: p2_graduation.FollowupIssueInfo(42, "open", False), 43: p2_graduation.FollowupIssueInfo(43, "open", True), 44: p2_graduation.FollowupIssueInfo(44, "closed", False)}, comments={42: []})
        for bad_num in (43, 44, 999):
            bad_res = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config=bad_num, io=io_pin, trusted_authors=BOT)
            self.assertEqual((bad_res.action, bad_res.gate_state, bad_res.followup_issue_ref), ("ineligible", "unchanged", None))
        with tempfile.TemporaryDirectory() as tmp:
            lp = Path(tmp) / "grad.lock"
            res_pin = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config=42, io=io_pin, trusted_authors=BOT, lock_path=lp)
            res_pin2 = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="42", io=io_pin, trusted_authors=BOT, lock_path=lp)
            self.assertEqual((res_pin.followup_issue_ref, res_pin2.reused_comment, len(io_pin.comments[42]), lp.exists()), (f"{REPO}#42", True, 1, True))
            with file_locks.exclusive_file_lock(lp):
                with self.assertRaises(file_locks.FileLockError):
                    file_locks.exclusive_file_lock(lp, timeout_seconds=0.0).__enter__()

    def test_require_owner_head_sha_mismatch_ineligible_and_dry_run(self) -> None:
        for ev in (_eval(eligible=False, reason="owner_decision_required", require_owner=True), _eval(eligible=True, reason="p2_round_limit_reached", require_owner=True)):
            io = FakeGraduationIO()
            res = p2_graduation.execute_p2_graduation(ev, repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io)
            self.assertEqual((res.action, res.gate_state, res.followup_issue_ref, io.calls), ("owner_decision_needed", "pending", None, []))
            self.assertNotIn(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX, res.graduation_comment_body)
        for bad_ev in (_eval(head_sha=HEAD_SHA_2), _eval(head_sha=""), _eval(head_sha=HEAD_SHA_2, require_owner=True, eligible=False, reason="owner_decision_required"), _eval(eligible=False, reason="p0_or_p1_present"), _eval(eligible=False, reason="p0_or_p1_present", require_owner=True), _eval(eligible=False, reason="below_p2_round_limit", counted=5), _eval(eligible=False, reason="p2_round_limit_disabled", limit=None), _eval(eligible=True, reason="p0_or_p1_present")):
            io = FakeGraduationIO()
            res = p2_graduation.execute_p2_graduation(bad_ev, repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io)
            self.assertEqual((res.action, res.gate_state, res.followup_issue_ref, io.calls), ("ineligible", "unchanged", None, []))

        io_exist, fake_tok = FakeGraduationIO(open_issue=99, comments={99: []}), "ghp_" + "a" * 36
        dr = p2_graduation.execute_p2_graduation(_eval(remaining=("codex:00000006", "SECRET_BAD_TOKEN", "F-->1")), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io_exist, dry_run=True, findings=(p2_cap.P2FollowupFinding("SECRET_BAD_ID", "/opt/private/secret.py", 5, f"leak {fake_tok}\x1b[31m", "codex"),))
        self.assertEqual((dr.action, dr.gate_state, dr.followup_issue_ref), ("dry_run", "unchanged", f"{REPO}#99"))
        for secret in ("SECRET_BAD_TOKEN", "SECRET_BAD_ID", "/opt/private", fake_tok, "\x1b"):
            self.assertTrue(secret not in dr.followup_comment_body and secret not in dr.graduation_comment_body)
        with self.assertRaises(ValueError) as ctx:
            p2_graduation.execute_p2_graduation(_eval(), repo="bad/../SECRET_REPO", pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io_exist)
        self.assertNotIn("SECRET_REPO", str(ctx.exception))

    def test_gh_io_adapter_issue_check_close_label_retry_and_pagination(self) -> None:
        seen: list[tuple[list[str], str | None]] = []

        def runner(cmd: Sequence[str], stdin: str | None, _timeout: float) -> subprocess.CompletedProcess[str]:
            seen.append((list(cmd), stdin))
            if cmd[1:3] == ["issue", "list"]:
                return subprocess.CompletedProcess(cmd, 0, '[{"number":120},{"number":45}]', "")
            if cmd[1:3] == ["issue", "create"] and len([c for c, _ in seen if c[1:3] == ["issue", "create"]]) == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "could not add label: 'code-mower:p2-followup' not found")
            if cmd[1:3] in (["label", "create"], ["issue", "close"]) or (cmd[1] == "api" and "DELETE" in cmd):
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1:3] == ["issue", "create"]:
                return subprocess.CompletedProcess(cmd, 0, f"https://github.com/{REPO}/issues/321\n", "")
            if cmd[1] == "api" and "POST" in cmd:
                return subprocess.CompletedProcess(cmd, 0, '{"id":777}', "")
            if cmd[1] == "api" and cmd[-1].endswith("/issues/43"):
                return subprocess.CompletedProcess(cmd, 0, '{"number":43,"state":"open","pull_request":{"url":"x"}}', "")
            if cmd[1] == "api" and cmd[-1].endswith("/issues/404"):
                return subprocess.CompletedProcess(cmd, 1, "", "HTTP 404: Not Found")
            return subprocess.CompletedProcess(cmd, 0, '[[{"id":11,"body":"c1","user":{"login":"github-actions[bot]"}}],[{"id":12,"body":"c2","user":{"login":"alice"}}]]', "")

        gh_io = p2_graduation.GhP2GraduationIO(runner=runner)
        self.assertEqual((gh_io.find_open_followup_issue(REPO, label=p2_cap.P2_FOLLOWUP_LABEL), gh_io.create_followup_issue(REPO, title="t", body="b", label=p2_cap.P2_FOLLOWUP_LABEL), gh_io.get_issue(REPO, 43), gh_io.get_issue(REPO, 404), gh_io.list_issue_comments(REPO, 321), gh_io.post_issue_comment(REPO, 321, "hello")), (45, 321, p2_graduation.FollowupIssueInfo(43, "open", True), None, (p2_graduation.FollowupIssueComment("c1", "github-actions[bot]", 11), p2_graduation.FollowupIssueComment("c2", "alice", 12)), 777))
        self.assertEqual(json.loads(seen[-1][1] or "{}"), {"body": "hello"})
        gh_io.close_issue(REPO, 321, comment="dup")
        gh_io.delete_issue_comment(REPO, 777)
        self.assertTrue("DELETE" in seen[-1][0] and seen[-1][0][-1].endswith("/issues/comments/777"))
        bad_io = p2_graduation.GhP2GraduationIO(runner=lambda cmd, _s, _t: subprocess.CompletedProcess(cmd, 1, "", "SECRET_TOKEN_LEAK"))
        with self.assertRaises(RuntimeError) as err:
            bad_io.find_open_followup_issue(REPO, label=p2_cap.P2_FOLLOWUP_LABEL)
        self.assertNotIn("SECRET_TOKEN_LEAK", str(err.exception))


if __name__ == "__main__":
    unittest.main()
