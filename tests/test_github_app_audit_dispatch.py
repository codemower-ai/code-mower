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
