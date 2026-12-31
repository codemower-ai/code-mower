import sys
import unittest
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from code_mower.github_app import audit_dispatch as audit

REPO, SHA = "owner/repo", "a" * 40
KEY = audit.AuditDispatchKey(" Owner/Repo ", 7, SHA, "OpenAI")
RAW = dict(repo=REPO, pr_number=7, head_sha=SHA, lane="openai", verdict="pass", digest="b" * 64, summary="No issues")
validate = partial(audit.validate_cloud_audit_publication_payload, expected_repo=REPO, trusted_lanes=["codex"])

class AuditDispatchTests(unittest.TestCase):
    def test_claims(self):
        self.assertEqual(KEY.storage_key(), f"{REPO}#7@{SHA}:codex")
        now, other = 0, audit.AuditDispatchKey(REPO, 7, "b" * 40, "codex")
        ledger = audit.IdempotentAuditDispatchLedger(clock=lambda: now, ttl_seconds=10, max_entries=2)
        self.assertRaises(audit.AuditDispatchError, validate, RAW, ledger=ledger)
        self.assertEqual([ledger.try_claim(k) for k in (KEY, KEY, other)], [True, False, True])
        self.assertTrue(ledger.try_claim(KEY, force_retry=True))
        ledger.try_claim(audit.AuditDispatchKey(REPO, 7, SHA, "claude"))
        self.assertEqual(validate(RAW, expected_pr_number=7, expected_head_sha=SHA, ledger=ledger).lane, "codex")
        self.assertRaises(audit.AuditDispatchError, validate, RAW | dict(head_sha=other.head_sha), ledger=ledger)
        now = 10
        self.assertRaises(audit.AuditDispatchError, validate, RAW, ledger=ledger)
        self.assertTrue(ledger.try_claim(KEY))
        ledger.release(KEY)
        self.assertRaises(audit.AuditDispatchError, validate, RAW, ledger=ledger)
        for opts in (dict(max_entries=True), dict(ttl_seconds=False), dict(ttl_seconds=float("nan")), dict(ttl_seconds=0)):
            self.assertRaises(audit.AuditDispatchError, audit.IdempotentAuditDispatchLedger, **opts)
    def test_persistence(self):
        with TemporaryDirectory() as tmp:
            ledger, path, link = audit.IdempotentAuditDispatchLedger(), Path(tmp, "state"), Path(tmp, "link")
            ledger.try_claim(KEY)
            ledger.save_json(path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            ledger.release(KEY)
            self.assertEqual(ledger.load_json(path), 1)
            self.assertFalse(ledger.try_claim(KEY))
            link.symlink_to(path)
            for operation in (ledger.load_json, ledger.save_json):
                self.assertRaises(audit.AuditDispatchError, operation, link)
            for bad in ("{", "{}", '{"entries":[],"schema":"wrong"}'):
                path.write_text(bad)
                self.assertRaises(audit.AuditDispatchError, ledger.load_json, path)
                self.assertTrue(ledger.has_dispatched(KEY))
    def test_plan(self):
        lanes = ["claude", "muse", "codex", "OpenAI", "gemini", "grok-bot", "devin"]
        plan = partial(audit.plan_lane_audit_dispatches, REPO, 7, SHA, lanes, now=0, excluded_vendors=["antigravity", "cursor", "cognition"],
                       ledger=audit.IdempotentAuditDispatchLedger(), existing_verdicts={"claude_audit": "PASS", "muse": "blocked", "codex": "pending"})
        request, = plan(claim=False)
        self.assertEqual((request.key, request.to_dict()["dispatch_id"]), (KEY, KEY.dispatch_id()))
        self.assertEqual((plan(), plan(), plan(claim=False)), ((request,), (), ()))
        self.assertEqual([r.key for r in plan(force_retry=True)], [KEY])
        self.assertNotIn("codex", [r.lane for r in plan(excluded_vendors=["openai"], force_retry=True)])
        for bad in (dict(excluded_vendors=[None]), dict(existing_verdicts={"codex": "unknown"}), dict(now=True), dict(now=float("nan")), dict(now=1e20)):
            self.assertRaises(audit.AuditDispatchError, plan, **bad)
    def test_verdicts(self):
        for verdict, state in ((" PASS ", "success"), ("blocked", "failure")):
            payload = validate(RAW | dict(verdict=verdict, findings_count=0, summary="Good " * 45 + "end", target_url="https://example.org/a/1?run=7"))
            status, check = payload.to_commit_status_payload(), payload.to_check_run_payload()
            self.assertEqual((status["context"], status["state"]), ("code-mower/audit/codex", state))
            self.assertLessEqual(len(status["description"]), 140)
            self.assertEqual((check["name"], check["conclusion"], check["head_sha"], check["details_url"]), (status["context"], state, SHA, status["target_url"]))
            self.assertIn(payload.digest, check["output"]["summary"])
        for bad in (dict(trusted_lanes=[]), dict(expected_pr_number=8), dict(expected_pr_number=7.0), dict(expected_head_sha="b" * 40), dict(ledger=True)):
            self.assertRaises(audit.AuditDispatchError, validate, RAW, **bad)
        self.assertRaises(audit.AuditDispatchError, audit.AuditVerdictPayload, **RAW, target_url="https://example.org:99999/a")
        for field, values in dict(repo=["bad", "other/repo"], lane=["a/b", None, "claude"], extra=[1], schema=[None], verdict=["pending", 1],
                                  head_sha=["a", "g" * 40, SHA.upper()], digest=["bad"], pr_number=[True, 0, 2**53], findings_count=[True, -1],
                                  summary=["x = 1", "print(42)", "diff --git a/b b/b", "Bearer " + "x" * 20, "/tmp/src/a", "@bot", "a\nb", "`x`", "a|b"],
                                  target_url=["http://example.org", "https://x@y", "https://example.org/?token=test", "https://example.org/?client%5Fsecret=test"]).items():
            for value in values:
                self.assertRaises(audit.AuditDispatchError, validate, RAW | {field: value})

    def test_blocked_findings_check_run_rendering_and_validation(self):
        f_p0 = {"finding_id": "F1", "severity": "P0", "file": "src/auth.py", "line": 18, "title": "Bypass check in token verifier", "fix_hint": "Require signature check before decoding payload"}
        f_p2 = {"finding_id": "F2", "severity": "P2", "file": "src/api.py", "line": 44, "title": "Missing upper bound on retry loop"}
        f_p3 = {"finding_id": "F3", "severity": "P3", "file": "src/util.py", "line": 7, "title": "Redundant branch in helper"}
        f_redacted = {"finding_id": "F4", "severity": "P1", "file": "[redacted-path]", "line": 9, "title": "Unsafe host path omitted from annotations"}
        f_line0 = {"finding_id": "F5", "severity": "P1", "file": "src/app.py", "line": 0, "title": "File-level issue without line number"}
        blocked = validate(RAW | dict(verdict="blocked", findings_count=12, findings=[f_p0, f_p2, f_p3, f_redacted, f_line0], findings_truncated=True))
        before_hash = hash(blocked)
        f_p0_copy = dict(f_p0)
        blocked_from_mutated = validate(RAW | dict(verdict="blocked", findings_count=12, findings=[f_p0_copy, f_p2, f_p3, f_redacted, f_line0], findings_truncated=True))
        f_p0_copy["title"] = "mutated caller dict"
        self.assertEqual((len({blocked, blocked_from_mutated}), hash(blocked_from_mutated), blocked.findings[0]["title"]), (1, before_hash, f_p0["title"]))
        with self.assertRaises(TypeError):
            blocked.findings[0]["title"] = "mutated"  # type: ignore[index]
        check = blocked.to_check_run_payload()
        out = check["output"]
        self.assertEqual(check["conclusion"], "failure")
        self.assertIn("| ID | Severity | File | Line | Title | Fix Hint |", out["text"])
        self.assertIn("| F1 | P0 | `src/auth.py` | 18 | Bypass check in token verifier | Require signature check before decoding payload |", out["text"])
        self.assertIn("| F2 | P2 | `src/api.py` | 44 | Missing upper bound on retry loop | - |", out["text"])
        self.assertIn("Showing 5 of 12 findings (truncated).", out["text"])
        self.assertLessEqual(len(out["text"]), 65_535)
        self.assertEqual(out["annotations"], [
            {"path": "src/auth.py", "start_line": 18, "end_line": 18, "annotation_level": "failure", "title": "[P0] F1", "message": "Bypass check in token verifier\nFix hint: Require signature check before decoding payload"},
            {"path": "src/api.py", "start_line": 44, "end_line": 44, "annotation_level": "warning", "title": "[P2] F2", "message": "Missing upper bound on retry loop"},
            {"path": "src/util.py", "start_line": 7, "end_line": 7, "annotation_level": "notice", "title": "[P3] F3", "message": "Redundant branch in helper"},
        ])
        no_hint = validate(RAW | dict(verdict="blocked", findings=[f_p2], findings_truncated=True)).to_check_run_payload()["output"]
        self.assertIn("| ID | Severity | File | Line | Title |", no_hint["text"])
        self.assertNotIn("Fix Hint", no_hint["text"])
        self.assertIn("Showing 1 of 1+ findings (truncated).", no_hint["text"])
        self.assertNotIn("annotations", validate(RAW | dict(verdict="blocked", findings=[f_redacted, f_line0])).to_check_run_payload()["output"])
        for quiet in (
            validate(RAW | dict(verdict="pass", findings=[f_p3])),
            validate(RAW | dict(verdict="blocked", findings=[])),
            validate(RAW | dict(verdict="blocked")),
        ):
            self.assertNotIn("text", quiet.to_check_run_payload()["output"])
            self.assertNotIn("annotations", quiet.to_check_run_payload()["output"])
        too_many = [{**f_p2, "finding_id": f"F{i}"} for i in range(1, 12)]
        for bad_overrides in (
            dict(findings="not-a-list"),
            dict(findings=too_many),
            dict(findings=[f_p2, f_p2]),
            dict(findings=[{**f_p2, "extra": "nope"}]),
            dict(findings=[{**f_p2, "file": "../etc/passwd"}]),
            dict(findings=[{**f_p2, "file": "/tmp/a.py"}]),
            dict(findings=[{**f_p2, "line": True}]),
            dict(findings=[{**f_p2, "fix_hint": ""}]),
            dict(findings=[{**f_p2, "fix_hint": "x = 1"}]),
            dict(findings=[{**f_p2, "fix_hint": "a|b"}]),
            dict(findings=[{**f_p2, "fix_hint": "line1\nline2"}]),
            dict(findings=[{**f_p2, "fix_hint": "Bearer " + "x" * 20}]),
            dict(findings=[{**f_p2, "fix_hint": "a" * 201}]),
            dict(findings_truncated="yes"),
            dict(findings_truncated=True),
            dict(findings=[f_p0, f_p2], findings_count=1),
        ):
            self.assertRaises(audit.AuditDispatchError, validate, RAW | bad_overrides)

    def test_unsorted_findings_sort_blockers_ahead_of_p3_across_payload_publication_and_worker(self):
        from code_mower import audit_publication as pub, worker

        # 1) AuditVerdictPayload + check-run table + annotations sort P0 < P1 < P2 < P3 stably.
        unsorted = [
            {"finding_id": "codex:00000000000000000001", "severity": "P3", "file": "src/u1.py", "line": 1, "title": "First nit"},
            {"finding_id": "codex:00000000000000000002", "severity": "P3", "file": "src/u2.py", "line": 2, "title": "Second nit"},
            {"finding_id": "codex:00000000000000000003", "severity": "P2", "file": "src/b1.py", "line": 10, "title": "Blocker A"},
            {"finding_id": "codex:00000000000000000004", "severity": "P0", "file": "src/c0.py", "line": 20, "title": "Critical zero"},
            {"finding_id": "codex:00000000000000000005", "severity": "P2", "file": "src/b2.py", "line": 30, "title": "Blocker B"},
            {"finding_id": "codex:00000000000000000006", "severity": "P1", "file": "src/h1.py", "line": 40, "title": "High one"},
        ]
        payload = validate(RAW | dict(verdict="blocked", findings_count=6, findings=unsorted))
        self.assertEqual(
            [(f["severity"], f["finding_id"]) for f in payload.findings],  # type: ignore[union-attr]
            [
                ("P0", "codex:00000000000000000004"),
                ("P1", "codex:00000000000000000006"),
                ("P2", "codex:00000000000000000003"),
                ("P2", "codex:00000000000000000005"),
                ("P3", "codex:00000000000000000001"),
                ("P3", "codex:00000000000000000002"),
            ],
        )
        out = payload.to_check_run_payload()["output"]
        self.assertLess(out["text"].index("codex:00000000000000000004"), out["text"].index("codex:00000000000000000006"))
        self.assertLess(out["text"].index("codex:00000000000000000006"), out["text"].index("codex:00000000000000000003"))
        self.assertLess(out["text"].index("codex:00000000000000000005"), out["text"].index("codex:00000000000000000001"))
        self.assertEqual([a["title"] for a in out["annotations"][:4]], [
            "[P0] codex:00000000000000000004",
            "[P1] codex:00000000000000000006",
            "[P2] codex:00000000000000000003",
            "[P2] codex:00000000000000000005",
        ])

        # 2) 15 P3s + 2 P2s in audit_publication and worker._extract_verdict_findings preserve both P2s first.
        many_raw = [
            {"severity": "P3", "file": f"src/p3_{i}.py", "line": i, "title": f"Advisory item {i}", "fix_hint": f"Optional polish {i}"}
            for i in range(1, 16)
        ] + [
            {"severity": "P2", "file": "src/core.py", "line": 88, "title": "First blocking defect", "fix_hint": "Validate payload before decode"},
            {"severity": "P2", "file": "src/core.py", "line": 99, "title": "Second blocking defect", "fix_hint": "Fail closed on missing field"},
        ]
        sanitized, total, truncated = pub.extract_sanitized_findings_with_metadata({"verdict": "BLOCKED", "findings": many_raw})
        self.assertEqual((len(sanitized), total, truncated), (pub.MAX_FINDINGS, 17, True))
        self.assertEqual([(f["severity"], f["title"]) for f in sanitized[:2]], [("P2", "First blocking defect"), ("P2", "Second blocking defect")])
        section = pub._render_findings_section(unsorted)
        self.assertLess(section.index("codex:00000000000000000004"), section.index("codex:00000000000000000001"))

        w_sanitized, w_total, w_trunc, *_ = worker._extract_verdict_findings({"findings": many_raw}, {"findings": many_raw}, raw_verdict="blocked", lane="codex")
        self.assertEqual((len(w_sanitized), w_total, w_trunc), (pub.MAX_FINDINGS, 17, True))
        self.assertEqual(
            [(f["severity"], f["title"], f.get("fix_hint")) for f in w_sanitized[:2]],
            [
                ("P2", "First blocking defect", "Validate payload before decode"),
                ("P2", "Second blocking defect", "Fail closed on missing field"),
            ],
        )

        # 3) worker._exec_lane_job_with_token persists findings sorted by severity in verdict.json.
        import json, tempfile  # noqa: E401
        from pathlib import Path
        from types import SimpleNamespace
        from unittest import mock
        from code_mower import codex_audit_pr
        from code_mower.provider_runners import github_pr, pr_worktree

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            verdict_out = tmp_path / "verdict.json"
            fake_res = SimpleNamespace(
                repo=REPO, pr_number=17, head_sha_start=SHA, head_sha_end=SHA, verdict="BLOCKED",
                parsed=SimpleNamespace(structured_findings=tuple(many_raw), blocker_severities=frozenset({"P0", "P1", "P2"})),
            )
            with (
                mock.patch.object(github_pr, "fetch_pull_request", return_value={"base": {"ref": "main", "sha": SHA, "repo": {"default_branch": "main"}}}),
                mock.patch.object(github_pr, "fetch_branch_head_sha", return_value=SHA),
                mock.patch.object(pr_worktree, "run_git", return_value=SimpleNamespace(returncode=0, stdout="")),
                mock.patch.object(pr_worktree, "run_git_text", return_value=""),
                mock.patch.object(pr_worktree, "fetch_base_ref_sha", return_value=SHA),
                mock.patch.object(pr_worktree, "verify_base_sha_is_ancestor", return_value=True),
                mock.patch.object(worker, "_read_default_branch_include_structured_findings", return_value=True),
                mock.patch.object(codex_audit_pr, "audit_pr", return_value=fake_res),
            ):
                rc = worker._exec_lane_job_with_token("codex", token="ghs_testtok", gh_cfg=None, repo=REPO, pr_number=17, head_sha=SHA, repo_path=tmp_path, verdict_out=verdict_out)
            self.assertEqual(rc, 0)
            persisted = json.loads(verdict_out.read_text(encoding="utf-8"))
            self.assertEqual([(f["severity"], f["title"]) for f in persisted["findings"][:2]], [("P2", "First blocking defect"), ("P2", "Second blocking defect")])

        # 4) Antigravity finalized JSON payload & summary file also sort findings by severity.
        from code_mower import antigravity_cli_audit_pr as agy

        with tempfile.TemporaryDirectory() as tmp2:
            summary_path = Path(tmp2) / "summary.json"
            agy_payload = agy._finalize_antigravity_payload(
                {"verdict": {"verdict": "blocked", "findings": list(many_raw)}, "diagnostics": {}, "output_paths": {"summary": str(summary_path)}},
                effort="high", delta_enabled=False, delta_text="", delta_source="none", output_dir=Path(tmp2),
            )
            self.assertEqual([(f["severity"], f["title"]) for f in agy_payload["verdict"]["findings"][:2]], [("P2", "First blocking defect"), ("P2", "Second blocking defect")])
            written = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual([(f["severity"], f["title"]) for f in written["verdict"]["findings"][:2]], [("P2", "First blocking defect"), ("P2", "Second blocking defect")])
