"""Unit tests for fail-closed P2-cap graduation executor and follow-up issue writer (#1252)."""

from __future__ import annotations

import json
import subprocess
import unittest
from typing import Sequence

from code_mower import p2_cap, p2_graduation

HEAD_SHA = "abcdef1234567890abcdef1234567890abcdef12"
HEAD_SHA_2 = "1234567890abcdef1234567890abcdef12345678"
REPO = "codemower-ai/code-mower"


class FakeGraduationIO:
    def __init__(self, *, open_issue: int | None = None, comments: dict[int, list[str]] | None = None, next_issue: int = 500) -> None:
        self.open_issue, self.next_issue = open_issue, next_issue
        self.comments: dict[int, list[str]] = {k: list(v) for k, v in (comments or {}).items()}
        self.calls: list[tuple[str, object]] = []

    def find_open_followup_issue(self, repo: str, *, label: str) -> int | None:
        self.calls.append(("find", (repo, label)))
        return self.open_issue

    def create_followup_issue(self, repo: str, *, title: str, body: str, label: str) -> int:
        self.calls.append(("create", (repo, title, label)))
        num, self.next_issue = self.next_issue, self.next_issue + 1
        self.open_issue = num
        self.comments.setdefault(num, [])
        return num

    def list_issue_comments(self, repo: str, issue_number: int) -> Sequence[str]:
        self.calls.append(("list", (repo, issue_number)))
        return tuple(self.comments.get(issue_number, ()))

    def post_issue_comment(self, repo: str, issue_number: int, body: str) -> None:
        self.calls.append(("comment", (repo, issue_number, body)))
        self.comments.setdefault(issue_number, []).append(body)


def _eval(
    *, eligible: bool = True, reason: str = "p2_round_limit_reached", counted: int = 6, limit: int | None = 6,
    require_owner: bool = False, remaining: tuple[str, ...] = ("codex:00000006", "codex:00000007"), resolved: int = 5,
) -> p2_cap.P2CapEvaluation:
    return p2_cap.P2CapEvaluation(eligible, reason, counted, limit, require_owner, remaining, resolved)


class P2GraduationExecutorTests(unittest.TestCase):
    def test_auto_create_issue_and_idempotent_rerun_deduplication(self) -> None:
        io = FakeGraduationIO(open_issue=None, next_issue=701)
        findings = (p2_cap.P2FollowupFinding("codex:00000006", "src/app.py", 42, "edge | case", "codex"),)
        res1 = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA.upper(), followup_issue_config="auto", io=io, findings=findings)
        self.assertEqual((res1.action, res1.gate_state, res1.followup_issue_ref, res1.created_issue, res1.reused_comment), ("graduated", "success", f"{REPO}#701", True, False))
        self.assertEqual([c[0] for c in io.calls], ["find", "create", "comment"])
        self.assertLessEqual(len(res1.gate_description), 140)
        marker = [ln for ln in res1.graduation_comment_body.splitlines() if ln.startswith(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX)][0]
        self.assertEqual(json.loads(marker[len(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX) : -len(" -->")].strip()), {"counted_rounds": 6, "followup_issue": f"{REPO}#701", "head_sha": HEAD_SHA, "limit": 6, "pr_number": 1252, "remaining_finding_ids": ["codex:00000006", "codex:00000007"]})
        self.assertIn(p2_graduation.format_p2_followup_entry_marker(pr_number=1252, head_sha=HEAD_SHA), io.comments[701][0])
        self.assertIn("| `codex:00000006` | codex | `src/app.py:42` | edge / case |", io.comments[701][0])

        res2 = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io, findings=findings)
        self.assertEqual((res2.action, res2.gate_state, res2.followup_issue_ref, res2.created_issue, res2.reused_comment, len(io.comments[701])), ("graduated", "success", f"{REPO}#701", False, True, 1))
        res3 = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA_2, followup_issue_config="auto", io=io)
        self.assertEqual((res3.created_issue, res3.reused_comment, len(io.comments[701])), (False, False, 2))

    def test_auto_reuse_existing_open_issue_and_pinned_issue_mode(self) -> None:
        io_auto = FakeGraduationIO(open_issue=88, comments={88: ["unrelated comment"]})
        res_auto = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io_auto)
        self.assertEqual((res_auto.action, res_auto.gate_state, res_auto.followup_issue_ref, res_auto.created_issue, res_auto.reused_comment), ("graduated", "success", f"{REPO}#88", False, False))
        self.assertEqual([c[0] for c in io_auto.calls], ["find", "list", "comment"])

        io_pin = FakeGraduationIO(open_issue=None, comments={42: []})
        res_pin = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config=42, io=io_pin)
        self.assertEqual((res_pin.action, res_pin.gate_state, res_pin.followup_issue_ref, res_pin.created_issue, res_pin.reused_comment), ("graduated", "success", f"{REPO}#42", False, False))
        self.assertEqual([c[0] for c in io_pin.calls], ["list", "comment"])
        res_pin2 = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="42", io=io_pin)
        self.assertEqual((res_pin2.reused_comment, len(io_pin.comments[42])), (True, 1))

    def test_require_owner_and_ineligible_fail_closed_without_io_mutations(self) -> None:
        for ev in (_eval(eligible=False, reason="owner_decision_required", require_owner=True), _eval(eligible=True, reason="p2_round_limit_reached", require_owner=True)):
            io = FakeGraduationIO()
            res = p2_graduation.execute_p2_graduation(ev, repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io)
            self.assertEqual((res.action, res.gate_state, res.followup_issue_ref, res.created_issue, res.reused_comment, io.calls), ("owner_decision_needed", "pending", None, False, False, []))
            self.assertNotIn(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX, res.graduation_comment_body)
            self.assertIn("owner decision required", res.graduation_comment_body)

        for bad_ev in (
            _eval(eligible=False, reason="p0_or_p1_present", require_owner=False),
            _eval(eligible=False, reason="p0_or_p1_present", require_owner=True),
            _eval(eligible=False, reason="below_p2_round_limit", counted=5, limit=6),
            _eval(eligible=False, reason="p2_round_limit_disabled", limit=None),
            _eval(eligible=True, reason="p0_or_p1_present", require_owner=False),
            _eval(eligible=True, reason="p2_round_limit_reached", counted=5, limit=6),
        ):
            io = FakeGraduationIO()
            res = p2_graduation.execute_p2_graduation(bad_ev, repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io)
            self.assertEqual((res.action, res.gate_state, res.followup_issue_ref, res.graduation_comment_body, io.calls), ("ineligible", "unchanged", None, "", []))

    def test_dry_run_sanitization_and_validation(self) -> None:
        io_empty = FakeGraduationIO(open_issue=None)
        dr1 = p2_graduation.execute_p2_graduation(_eval(), repo=REPO, pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io_empty, dry_run=True)
        self.assertEqual((dr1.action, dr1.gate_state, dr1.followup_issue_ref, dr1.created_issue, [c[0] for c in io_empty.calls]), ("dry_run", "unchanged", None, False, ["find"]))

        io_exist, fake_tok = FakeGraduationIO(open_issue=99, comments={99: []}), "ghp_" + "a" * 36
        dr2 = p2_graduation.execute_p2_graduation(
            _eval(remaining=("codex:00000006", "SECRET_BAD_TOKEN", "F-->1")), repo=REPO, pr_number=1252, head_sha=HEAD_SHA,
            followup_issue_config="auto", io=io_exist, dry_run=True,
            findings=(p2_cap.P2FollowupFinding("SECRET_BAD_ID", "/opt/private/secret.py", 5, f"leak {fake_tok}\x1b[31m", "codex"),),
        )
        self.assertEqual((dr2.action, dr2.gate_state, dr2.followup_issue_ref, dr2.reused_comment, [c[0] for c in io_exist.calls]), ("dry_run", "unchanged", f"{REPO}#99", False, ["find", "list"]))
        for secret in ("SECRET_BAD_TOKEN", "SECRET_BAD_ID", "/opt/private", fake_tok, "\x1b"):
            self.assertTrue(secret not in dr2.followup_comment_body and secret not in dr2.graduation_comment_body)

        with self.assertRaises(ValueError) as ctx:
            p2_graduation.execute_p2_graduation(_eval(), repo="bad/../SECRET_REPO", pr_number=1252, head_sha=HEAD_SHA, followup_issue_config="auto", io=io_empty)
        self.assertNotIn("SECRET_REPO", str(ctx.exception))

    def test_gh_io_adapter_commands_label_retry_and_pagination(self) -> None:
        seen: list[tuple[list[str], str | None]] = []

        def runner(cmd: Sequence[str], stdin: str | None, _timeout: float) -> subprocess.CompletedProcess[str]:
            seen.append((list(cmd), stdin))
            if cmd[1:3] == ["issue", "list"]:
                return subprocess.CompletedProcess(cmd, 0, '[{"number":120},{"number":45}]', "")
            if cmd[1:3] == ["issue", "create"] and len([c for c, _ in seen if c[1:3] == ["issue", "create"]]) == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "could not add label: 'code-mower:p2-followup' not found")
            if cmd[1:3] == ["label", "create"] or cmd[1:3] == ["issue", "comment"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1:3] == ["issue", "create"]:
                return subprocess.CompletedProcess(cmd, 0, f"https://github.com/{REPO}/issues/321\n", "")
            if cmd[1] == "api":
                return subprocess.CompletedProcess(cmd, 0, '[[{"body":"c1"}],[{"body":"c2"}]]', "")
            return subprocess.CompletedProcess(cmd, 1, "", "SECRET_ERR")

        gh_io = p2_graduation.GhP2GraduationIO(runner=runner)
        self.assertEqual((gh_io.find_open_followup_issue(REPO, label=p2_cap.P2_FOLLOWUP_LABEL), gh_io.create_followup_issue(REPO, title="t", body="issue body", label=p2_cap.P2_FOLLOWUP_LABEL), gh_io.list_issue_comments(REPO, 321)), (45, 321, ("c1", "c2")))
        gh_io.post_issue_comment(REPO, 321, "hello")
        self.assertTrue(seen[-1][1] == "hello" and "--body-file" in seen[-1][0])

        bad_io = p2_graduation.GhP2GraduationIO(runner=lambda cmd, _s, _t: subprocess.CompletedProcess(cmd, 1, "", "SECRET_TOKEN_LEAK"))
        with self.assertRaises(RuntimeError) as err:
            bad_io.find_open_followup_issue(REPO, label=p2_cap.P2_FOLLOWUP_LABEL)
        self.assertNotIn("SECRET_TOKEN_LEAK", str(err.exception))


if __name__ == "__main__":
    unittest.main()
