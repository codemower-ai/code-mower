"""Cross-repo contract tests pinning the live 12-key `/api/ingest` JSON receipt shape."""
from __future__ import annotations

import json
import logging
import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from code_mower.cloud_client.upload import INGEST_RECEIPT_KEYS, ingest_response_accepted, valid_ingest_receipt  # noqa: E402
from code_mower.github_app import cloud_telemetry  # noqa: E402
from tests.test_cloud_gate_telemetry import _MockIngestServer  # noqa: E402

SYNTHETIC_CRED = "cmw_test_synthetic_contract_cred_001"
EXPECTED_INGEST_RECEIPT_KEYS = frozenset({
    "ok", "stored", "uploadId", "createdAt", "reportCount", "reportKinds",
    "acceptedEventCount", "duplicateEventCount", "eventCount", "eventTypes",
    "aggregateRefreshStatus", "reportTextStored",
})


def _production_receipt(**overrides: Any) -> dict[str, Any]:
    """Return the exact 12-key JSON receipt produced by codemower.com `/api/ingest`."""
    receipt: dict[str, Any] = {
        "ok": True,
        "stored": True,
        "uploadId": "550e8400-e29b-41d4-a716-446655440000",
        "createdAt": "2026-12-30T12:34:56.789Z",
        "reportCount": 0,
        "reportKinds": [],
        "acceptedEventCount": 1,
        "duplicateEventCount": 0,
        "eventCount": 1,
        "eventTypes": ["reviewer_run"],
        "aggregateRefreshStatus": "complete",
        "reportTextStored": False,
    }
    receipt.update(overrides)
    return receipt


class IngestReceiptContractTests(unittest.TestCase):
    def test_ingest_receipt_keys_pin_exact_12_key_contract(self) -> None:
        self.assertEqual(INGEST_RECEIPT_KEYS, EXPECTED_INGEST_RECEIPT_KEYS)
        self.assertEqual(len(INGEST_RECEIPT_KEYS), 12)
        self.assertEqual(frozenset(_production_receipt().keys()), EXPECTED_INGEST_RECEIPT_KEYS)

    def test_production_receipt_variants_and_duplicate_accounting_accepted(self) -> None:
        for refresh_status in ("complete", "not_needed", "stale"):
            receipt = _production_receipt(aggregateRefreshStatus=refresh_status)
            kw = dict(sent_event_count=1, sent_event_type_counts={"reviewer_run": 1}, sent_report_count=0, sent_report_kinds=frozenset(), sent_report_text_included=False)
            self.assertTrue(valid_ingest_receipt(receipt, **kw), msg=refresh_status)
            self.assertTrue(ingest_response_accepted(receipt, **kw), msg=refresh_status)

        cases = (
            (3, {"reviewer_run": 3}, {"acceptedEventCount": 3, "eventCount": 3, "duplicateEventCount": 0, "eventTypes": ["reviewer_run"]}),
            (3, {"reviewer_run": 3}, {"acceptedEventCount": 3, "eventCount": 2, "duplicateEventCount": 1, "eventTypes": ["reviewer_run"]}),
            (3, {"reviewer_run": 3}, {"acceptedEventCount": 3, "eventCount": 0, "duplicateEventCount": 3, "eventTypes": [], "aggregateRefreshStatus": "not_needed"}),
            (3, {"reviewer_run": 2, "gate_run": 1}, {"acceptedEventCount": 3, "eventCount": 2, "duplicateEventCount": 1, "eventTypes": ["reviewer_run"]}),
            (0, {}, {"acceptedEventCount": 0, "eventCount": 0, "duplicateEventCount": 0, "eventTypes": [], "aggregateRefreshStatus": "not_needed"}),
        )
        for sent_n, type_counts, overrides in cases:
            receipt = _production_receipt(**overrides)
            self.assertTrue(
                valid_ingest_receipt(receipt, sent_event_count=sent_n, sent_event_type_counts=type_counts, sent_report_count=0, sent_report_kinds=frozenset(), sent_report_text_included=False),
                msg=str((sent_n, overrides)),
            )

        self.assertTrue(valid_ingest_receipt(_production_receipt(createdAt="2026-12-30T12:34:56+00:00"), sent_event_count=1))

    def test_contract_rejects_configless_extra_keys_mismatched_counts_and_errors(self) -> None:
        configless_dry_run = {
            "ok": True,
            "stored": False,
            "mode": "configless-validation",
            "reportCount": 0,
            "reportKinds": [],
            "eventCount": 1,
            "eventTypes": ["reviewer_run"],
        }
        self.assertFalse(valid_ingest_receipt(configless_dry_run, sent_event_count=1))
        self.assertFalse(ingest_response_accepted(configless_dry_run, sent_event_count=1))

        bad_receipts: list[tuple[str, dict[str, Any], int, dict[str, int]]] = [
            ("unknown_extra_key", _production_receipt(unexpectedKey=True), 1, {"reviewer_run": 1}),
            ("mode_key_added", _production_receipt(mode="production"), 1, {"reviewer_run": 1}),
            ("ok_false", _production_receipt(ok=False), 1, {"reviewer_run": 1}),
            ("stored_false", _production_receipt(stored=False), 1, {"reviewer_run": 1}),
            ("accepted_mismatch", _production_receipt(acceptedEventCount=2, eventCount=1, duplicateEventCount=0), 1, {"reviewer_run": 1}),
            ("sum_less_than_sent", _production_receipt(acceptedEventCount=3, eventCount=1, duplicateEventCount=1), 3, {"reviewer_run": 3}),
            ("sum_greater_than_sent", _production_receipt(acceptedEventCount=2, eventCount=2, duplicateEventCount=1), 2, {"reviewer_run": 2}),
            ("invalid_refresh_status", _production_receipt(aggregateRefreshStatus="pending"), 1, {"reviewer_run": 1}),
            ("empty_upload_id", _production_receipt(uploadId="   "), 1, {"reviewer_run": 1}),
            ("naive_created_at", _production_receipt(createdAt="2026-12-30T12:34:56"), 1, {"reviewer_run": 1}),
            ("report_text_stored_without_reports", _production_receipt(reportTextStored=True), 1, {"reviewer_run": 1}),
            ("event_types_nonempty_when_zero_inserted", _production_receipt(acceptedEventCount=1, eventCount=0, duplicateEventCount=1, eventTypes=["reviewer_run"]), 1, {"reviewer_run": 1}),
            ("event_types_empty_when_inserted", _production_receipt(acceptedEventCount=1, eventCount=1, duplicateEventCount=0, eventTypes=[]), 1, {"reviewer_run": 1}),
            ("event_type_not_sent", _production_receipt(eventTypes=["gate_run"]), 1, {"reviewer_run": 1}),
            ("missing_dominant_event_type", _production_receipt(acceptedEventCount=3, eventCount=2, duplicateEventCount=1, eventTypes=["gate_run"]), 3, {"reviewer_run": 2, "gate_run": 1}),
        ]
        for label, receipt, sent_n, type_counts in bad_receipts:
            with self.subTest(case=label):
                kw = dict(sent_event_count=sent_n, sent_event_type_counts=type_counts, sent_report_count=0, sent_report_kinds=frozenset(), sent_report_text_included=False)
                self.assertFalse(valid_ingest_receipt(receipt, **kw))
                self.assertFalse(ingest_response_accepted(receipt, **kw))

    def test_cloud_gate_telemetry_emitter_post_end_to_end_ack_handling(self) -> None:
        payload = cloud_telemetry.build_reviewer_run_upload_payload(
            repo="acme/demo",
            pr_number=42,
            head_sha="a" * 40,
            lane="codex",
            status="pass",
            findings_count=0,
            severity_counts={"P0": 0, "P1": 0, "P2": 0, "P3": 0},
            duration_seconds=3.5,
            model="gpt-5.4",
            effort="medium",
        )
        for status_code, receipt in (
            (200, _production_receipt(aggregateRefreshStatus="complete")),
            (200, _production_receipt(aggregateRefreshStatus="stale")),
            (200, _production_receipt(eventCount=0, duplicateEventCount=1, eventTypes=[], aggregateRefreshStatus="not_needed")),
        ):
            with _MockIngestServer(status=status_code, response_body=json.dumps(receipt).encode("utf-8")) as srv:
                em = cloud_telemetry.CloudGateTelemetryEmitter(srv.url, SYNTHETIC_CRED, allow_insecure_localhost=True)
                try:
                    self.assertTrue(em._post(payload), msg=str(receipt))
                finally:
                    em.close()

        rejected_cases = (
            (202, {"ok": True, "stored": False, "mode": "configless-validation", "reportCount": 0, "reportKinds": [], "eventCount": 1, "eventTypes": ["reviewer_run"]}),
            (200, _production_receipt(extraField="drift")),
            (200, _production_receipt(acceptedEventCount=2, eventCount=2, duplicateEventCount=0)),
            (200, _production_receipt(ok=False)),
            (200, _production_receipt(reportTextStored=True)),
            (500, {"ok": False, "error": "ingest_storage_failed"}),
        )
        for status_code, receipt in rejected_cases:
            with _MockIngestServer(status=status_code, response_body=json.dumps(receipt).encode("utf-8")) as srv, self.assertLogs(cloud_telemetry._LOGGER, level=logging.WARNING):
                em = cloud_telemetry.CloudGateTelemetryEmitter(srv.url, SYNTHETIC_CRED, allow_insecure_localhost=True)
                try:
                    self.assertFalse(em._post(payload), msg=str((status_code, receipt)))
                finally:
                    em.close()


if __name__ == "__main__":
    unittest.main()
