"""Unit tests for HMAC-SHA256 signed managed review evidence envelopes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from typing import Any

from code_mower.managed_reviewer import (
    HttpResponse,
    ManagedFinding,
    ManagedReviewResult,
    collect_api_pr_diff,
    sign_evidence_envelope,
    verify_evidence_envelope,
)

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40


def _json_resp(payload: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(status, json.dumps(payload).encode("utf-8"))


class EvidenceEnvelopeTests(unittest.TestCase):
    def test_sign_verify_replay_tamper_and_zero_disk_or_diff_leak(self) -> None:
        raw_marker = "UNIQUE_RAW_SOURCE_LINE_9981"

        def transport(method: str, url: str, headers: Any, body: Any, timeout: float) -> HttpResponse:
            if "/files" not in url:
                return _json_resp({"head": {"sha": HEAD_SHA}, "base": {"sha": BASE_SHA, "repo": {"id": 42}}, "changed_files": 1})
            return _json_resp([{"filename": "src/m.py", "status": "modified", "patch": f"@@ -0,0 +1 @@\n+{raw_marker}", "additions": 1, "deletions": 0, "changes": 1}])

        with tempfile.TemporaryDirectory() as tmpdir:
            cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                diff = collect_api_pr_diff(owner="owner", repo="repo", pr_number=42, head_sha=HEAD_SHA, transport=transport)
                assert diff.diff_identity is not None
                result = ManagedReviewResult("openai", "ok", "BLOCKED", (ManagedFinding("P2", "correctness", "src/m.py", 1, 1),), None, HEAD_SHA, diff.diff_identity)
                envelope = sign_evidence_envelope(
                    tenant_id="tenant-1", installation_id=101, repository_id=202, pr_number=42, head_sha=HEAD_SHA,
                    diff_identity=diff.diff_identity, lane="openai", evaluation_kind="live_enforced",
                    provenance_status="verified", result=result, secret="signing-material", now=1_700_000_000, collected_diff=diff,
                )
                self.assertEqual(list(Path(tmpdir).iterdir()), [])
            finally:
                os.chdir(cwd)

        serialized = json.dumps(envelope)
        self.assertNotIn(raw_marker, serialized)
        self.assertEqual(verify_evidence_envelope(envelope, "signing-material", now=1_700_000_060, expected_bindings={"head_sha": HEAD_SHA, "diff_identity": diff.diff_identity}), (True, None))
        self.assertEqual(verify_evidence_envelope(envelope, "signing-material", now=1_700_000_061), (False, "envelope_expired"))
        self.assertEqual(verify_evidence_envelope(envelope, "signing-material", now=1_699_999_990), (False, "envelope_future_dated"))
        self.assertEqual(verify_evidence_envelope(envelope, "signing-material", now=1_700_000_010, max_age_seconds=120), (False, "invalid_replay_window"))
        self.assertEqual(verify_evidence_envelope(envelope, "signing-material", now=1_700_000_010, expected_bindings={"head_sha": BASE_SHA}), (False, "binding_mismatch:head_sha"))

        for key, bad_val in (("head_sha", BASE_SHA), ("diff_identity", "0" * 64)):
            tampered = json.loads(serialized)
            tampered["payload"][key] = bad_val
            self.assertEqual(verify_evidence_envelope(tampered, "signing-material", now=1_700_000_010), (False, "invalid_signature"))

        non_ascii_sig = json.loads(serialized)
        non_ascii_sig["signature"] = "é" * 64
        self.assertEqual(verify_evidence_envelope(non_ascii_sig, "signing-material", now=1_700_000_010), (False, "invalid_signature"))

        unhashable = json.loads(serialized)
        unhashable["payload"]["lane"] = ["openai"]
        self.assertEqual(verify_evidence_envelope(unhashable, "signing-material", now=1_700_000_010), (False, "invalid_binding:lane"))

        extra_key = json.loads(serialized)
        extra_key["payload"]["extra_blob"] = "raw code"
        self.assertEqual(verify_evidence_envelope(extra_key, "signing-material", now=1_700_000_010), (False, "unexpected_envelope_key"))

        with self.assertRaises(ValueError):
            sign_evidence_envelope(tenant_id="t", installation_id=1, repository_id=2, pr_number=1, head_sha=BASE_SHA, diff_identity=diff.diff_identity, lane="openai", evaluation_kind="live_enforced", provenance_status="verified", result=result, secret="s", now=1_700_000_000)
        with self.assertRaises(ValueError):
            sign_evidence_envelope(tenant_id="t", installation_id=1, repository_id=2, pr_number=1, head_sha=HEAD_SHA, diff_identity=diff.diff_identity, lane="openai", evaluation_kind="live_enforced", provenance_status="verified", result=ManagedReviewResult("openai", "error", reason="raw source leak!"), secret="s", now=1_700_000_000)
        secret_finding = ManagedReviewResult("openai", "ok", "BLOCKED", (ManagedFinding("P1", "security", "src/" + "AKIA" + "8" * 16 + ".py", 1, 1),), None, HEAD_SHA, diff.diff_identity)
        with self.assertRaises(ValueError):
            sign_evidence_envelope(tenant_id="t", installation_id=1, repository_id=2, pr_number=1, head_sha=HEAD_SHA, diff_identity=diff.diff_identity, lane="openai", evaluation_kind="live_enforced", provenance_status="verified", result=secret_finding, secret="s", now=1_700_000_000)


if __name__ == "__main__":
    unittest.main()
