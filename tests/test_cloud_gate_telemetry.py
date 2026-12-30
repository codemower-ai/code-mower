"""Tests for Cloud Gate metadata-only reviewer_run telemetry emission and worker forwarding."""
from __future__ import annotations

import json, logging, os, sys, tempfile, threading, time, unittest  # noqa: E401
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path: sys.path.insert(0, str(ROOT / "src"))  # noqa: E701

from code_mower import claude_audit_pr, worker  # noqa: E402
from code_mower.cloud_client.bundle import validate_metadata_payload  # noqa: E402
from code_mower.cloud_client.events import EVENT_SCHEMA, validate_cloud_event  # noqa: E402
from code_mower.cloud_client.upload import UPLOAD_SCHEMA, valid_ingest_receipt  # noqa: E402
from code_mower.github_app import audit_dispatch, cloud_telemetry, worker_api  # noqa: E402
from code_mower.github_app.audit_dispatch import AuditDispatchError, AuditDispatchKey, AuditVerdictPayload  # noqa: E402
from code_mower.github_app.state_store import GateStateStore  # noqa: E402
from code_mower.github_app.webhook import compute_webhook_signature  # noqa: E402
from tests.test_github_app_worker_api import _make_reconciler  # noqa: E402
from tests.test_worker_daemon import _MockControlPlane, _create_remote_bare_repo, _git  # noqa: E402

REPO, SHA, DIGEST = "Acme/Widget", "a" * 40, "b" * 64
CLOUD_CRED, WORKER_CRED = "cmw_test_synthetic_telemetry_cred_999", "worker-test-hmac-val"

class _MockIngestServer:
    def __init__(self, *, status: int = 200, delay: float = 0.0, location: str | None = None, response_body: bytes | None = None) -> None:
        self.status, self.delay, self.location, self.response_body, self.received, self._lock = status, delay, location, response_body, [], threading.Lock()
        parent = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None: return  # noqa: A002, E704
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if parent.delay > 0: time.sleep(parent.delay)  # noqa: E701
                with parent._lock: parent.received.append(({k.lower(): v for k, v in self.headers.items()}, json.loads(raw.decode("utf-8")) if raw else {}))  # noqa: E701
                self.send_response(parent.status)
                if parent.location: self.send_header("Location", parent.location)  # noqa: E701
                out = parent.response_body if parent.response_body is not None else (b'{"ok":true,"accepted":1}' if 200 <= parent.status < 300 else b'{"error":"fail"}')
                self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)  # noqa: E702
            do_GET = do_POST  # noqa: N815
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url, self._thread = f"http://127.0.0.1:{self._server.server_port}/api/ingest", threading.Thread(target=self._server.serve_forever, daemon=True)
    def __enter__(self) -> _MockIngestServer: self._thread.start(); return self  # noqa: E702, E704
    def __exit__(self, *_exc: object) -> None: self._server.shutdown(); self._server.server_close(); self._thread.join(timeout=2.0)  # noqa: E702, E704

class CloudGateTelemetryTests(unittest.TestCase):
    def tearDown(self) -> None: cloud_telemetry.reset_default_emitter()  # noqa: E704

    def test_activation_gate_and_verdict_validation(self) -> None:
        ep, tok = cloud_telemetry.CLOUD_ENDPOINT_ENV, cloud_telemetry.CLOUD_TOKEN_ENV
        for env in ({}, {ep: "https://codemower.com/api/ingest"}, {tok: CLOUD_CRED}, {ep: "http://codemower.com/api/ingest", tok: CLOUD_CRED}, {ep: "http://127.0.0.1:8000/api/ingest", tok: CLOUD_CRED}, {ep: "https://codemower.com/api/ingest?x=1", tok: CLOUD_CRED}, {ep: "https://u:p@codemower.com/api/ingest", tok: CLOUD_CRED}, {ep: "https://codemower.com/api/ingest", tok: "bad cred"}):
            self.assertIsNone(cloud_telemetry.CloudGateTelemetryEmitter.from_env(env))
        em = cloud_telemetry.CloudGateTelemetryEmitter.from_env({ep: "https://codemower.com/api/ingest", tok: CLOUD_CRED, cloud_telemetry.CLOUD_TEAM_ID_ENV: "team-42", cloud_telemetry.CLOUD_INSTALL_ID_ENV: "inst-7"})
        assert em is not None
        self.assertEqual((em.endpoint, em.team_id, em.install_id), ("https://codemower.com/api/ingest", "team-42", "inst-7"))
        em.close()
        local_em = cloud_telemetry.CloudGateTelemetryEmitter.from_env({ep: "http://127.0.0.1:9999/api/ingest", tok: CLOUD_CRED}, allow_insecure_localhost=True)
        assert local_em is not None; local_em.close()  # noqa: E702
        base = dict(repo=REPO, pr_number=12, head_sha=SHA, lane="codex", verdict="blocked", digest=DIGEST, summary="One defect", findings_count=3)
        legacy = AuditVerdictPayload(**base)
        self.assertEqual((legacy.duration_seconds, legacy.model, legacy.effort, legacy.severity_counts), (None, None, None, None))
        enriched = AuditVerdictPayload(**base, duration_seconds=12.3456, model="gpt-5.4", effort="HIGH", severity_counts={"P0": 1, "P1": 0, "P2": 2, "P3": 0})
        self.assertEqual((enriched.duration_seconds, enriched.model, enriched.effort, dict(enriched.severity_counts or {}), isinstance(hash(enriched), int)), (12.346, "gpt-5.4", "high", {"P0": 1, "P1": 0, "P2": 2, "P3": 0}, True))
        with self.assertRaises(TypeError): enriched.severity_counts["P0"] = 9  # type: ignore[index]  # noqa: E701
        for bad in (dict(duration_seconds=True), dict(duration_seconds=-1.0), dict(duration_seconds=float("nan")), dict(duration_seconds=99_999.0), dict(model="bad model"), dict(model="sk-proj-" + "a" * 24), dict(model=CLOUD_CRED), dict(effort="max"), dict(severity_counts={}), dict(severity_counts={"P4": 1}), dict(severity_counts={"P0": True})):
            with self.assertRaises(AuditDispatchError): audit_dispatch.validate_cloud_audit_publication_payload(base | bad, trusted_lanes=("codex",), expected_repo=REPO)  # noqa: E701

    def test_payload_schema_privacy_and_queue_fail_open(self) -> None:
        verdict = AuditVerdictPayload(
            repo=REPO, pr_number=5, head_sha=SHA, lane="claude", verdict="blocked", digest=DIGEST, summary="Blocked findings", findings_count=12,
            findings=({"finding_id": "claude:111111111111", "severity": "P0", "file": "src/secret_file.py", "line": 9, "title": "Private finding title must never upload", "fix_hint": "Private fix hint"},),
            findings_truncated=True, duration_seconds=4.25, model="claude-sonnet-4-6", effort="high", severity_counts={"P0": 1, "P1": 2, "P2": 9, "P3": 0},
        )
        with _MockIngestServer() as ingest:
            em = cloud_telemetry.CloudGateTelemetryEmitter(ingest.url, CLOUD_CRED, team_id="team-1", install_id="inst-2", allow_insecure_localhost=True)
            self.assertTrue(em.emit_verdict(verdict, job_id="dispatch-1", attempt=0) and em.flush(timeout=3.0))
            self.assertFalse(em.enqueue({"events": [{"raw_diff": "secret"}]}))
            # Unserializable payload fails open without killing the daemon thread.
            self.assertTrue(em.enqueue({"bad": float("nan")}) and em.emit_verdict(verdict, job_id="dispatch-2", attempt=0) and em.flush(timeout=3.0))
            self.assertEqual((em.stats()["sent"], em.stats()["failed"], em.stats()["dropped"]), (2, 1, 1))
            em.close()
        # Omitted findings_count derives finding_count from severity_counts; mismatched counts omit p0..p3.
        derived = cloud_telemetry.build_reviewer_run_upload_payload(repo=REPO, pr_number=5, head_sha=SHA, lane="claude", status="blocked", severity_counts={"P0": 1, "P1": 2, "P2": 0, "P3": 0})
        self.assertEqual(derived["events"][0]["metrics"], {"finding_count": 3, "p0_count": 1, "p1_count": 2, "p2_count": 0, "p3_count": 0})
        mismatch = cloud_telemetry.build_reviewer_run_upload_payload(repo=REPO, pr_number=5, head_sha=SHA, lane="claude", status="blocked", findings_count=5, severity_counts={"P0": 1, "P1": 0, "P2": 0, "P3": 0})
        self.assertEqual((mismatch["events"][0]["metrics"], mismatch["events"][0]["dimensions"]["severity_count_source"]), ({"finding_count": 5}, "unavailable"))
        # Truncated legacy findings without authoritative findings_count/severity_counts omit finding_count instead of reporting len(findings).
        trunc_legacy = cloud_telemetry.build_reviewer_run_upload_payload(
            repo=REPO, pr_number=5, head_sha=SHA, lane="claude", status="blocked",
            findings=({"finding_id": "claude:111111111111", "severity": "P1", "file": "src/a.py", "line": 1, "title": "Bug"},),
            findings_truncated=True,
        )
        trunc_ev = validate_cloud_event(trunc_legacy["events"][0])
        self.assertEqual((trunc_ev["metrics"], trunc_ev["dimensions"]["severity_count_source"], trunc_ev["dimensions"]["finding_count_source"], trunc_ev["dimensions"]["findings_truncated"]), ({}, "unavailable", "unavailable", True))
        # Truncated findings whose findings_count only equals len(findings) without severity_counts also omit finding_count.
        trunc_slice_len = cloud_telemetry.build_reviewer_run_upload_payload(
            repo=REPO, pr_number=5, head_sha=SHA, lane="claude", status="blocked", findings_count=1,
            findings=({"finding_id": "claude:111111111111", "severity": "P1", "file": "src/a.py", "line": 1, "title": "Bug"},),
            findings_truncated=True,
        )
        self.assertEqual((trunc_slice_len["events"][0]["metrics"], trunc_slice_len["events"][0]["dimensions"]["finding_count_source"]), ({}, "unavailable"))
        # Truncated findings WITH authoritative findings_count > len(findings) keep finding_count while omitting p0..p3 when severity_counts is absent.
        trunc_counted = cloud_telemetry.build_reviewer_run_upload_payload(
            repo=REPO, pr_number=5, head_sha=SHA, lane="claude", status="blocked", findings_count=15,
            findings=({"finding_id": "claude:111111111111", "severity": "P1", "file": "src/a.py", "line": 1, "title": "Bug"},),
            findings_truncated=True,
        )
        self.assertEqual((trunc_counted["events"][0]["metrics"], trunc_counted["events"][0]["dimensions"]["severity_count_source"], trunc_counted["events"][0]["dimensions"]["findings_truncated"]), ({"finding_count": 15}, "unavailable", True))
        headers, body = ingest.received[0]
        self.assertEqual((headers["authorization"], body["schema"], body["upload_mode"], body["repo_slug"], body["team_id"], body["install_id"], body["reports"]), (f"Bearer {CLOUD_CRED}", UPLOAD_SCHEMA, "metadata_only", "acme/widget", "team-1", "inst-2", []))
        validate_metadata_payload(body)
        ev = validate_cloud_event(body["events"][0])
        self.assertEqual((ev["schema"], ev["event_type"], ev["source"], ev["provider"], ev["status"], ev["tool"]["tool_name"], ev["tool"]["model"]), (EVENT_SCHEMA, "reviewer_run", "cloud_gate", "claude", "blocked", "claude", "claude-sonnet-4-6"))
        self.assertRegex(ev["event_id"], r"^cloud-gate-[0-9a-f]{24}$")
        self.assertEqual(ev["metrics"], {"finding_count": 12, "p0_count": 1, "p1_count": 2, "p2_count": 9, "p3_count": 0, "duration_seconds": 4.25})
        self.assertEqual((ev["dimensions"]["lane_id"], ev["dimensions"]["pr_number"], ev["dimensions"]["head_sha"], ev["dimensions"]["effort"], ev["dimensions"]["verdict"], ev["dimensions"]["gate_mode"]), ("claude", 5, SHA, "high", "blocked", "cloud_app"))
        raw_json = json.dumps(body)
        for forbidden in ("Private finding title", "Private fix hint", "secret_file.py", CLOUD_CRED): self.assertNotIn(forbidden, raw_json)  # noqa: E701
        with _MockIngestServer() as redir_target:
            for status, loc, resp_body in (
                (500, None, None), (302, redir_target.url, None), (200, None, b'{"ok":false,"accepted":1}'), (200, None, b"<html>bad</html>"),
                (200, None, b'["not-an-object"]'), (200, None, b'{}'), (200, None, b''), (200, None, b'{"ok":true}'),
                (200, None, b'{"status":"accepted","accepted":1}'), (200, None, b'{"ok":null,"accepted":1}'), (200, None, b'{"ok":"true","accepted":1}'),
                (200, None, b'{"ok":true,"accepted":1,"error":"bad_payload"}'), (200, None, b'{"ok":true,"accepted":1,"errors":["invalid event"]}'),
                (200, None, b'{"ok":true,"accepted":1,"rejected":["ev-1"]}'), (200, None, b'{"ok":true,"accepted":1,"rejected":true}'),
                (200, None, b'{"ok":true,"accepted":1,"rejected_count":1}'), (200, None, b'{"ok":true,"accepted":0}'), (200, None, b'{"ok":true,"accepted_count":0}'),
                (200, None, b'{"ok":true,"stored":true,"acceptedEventCount":1,"eventCount":1,"duplicateEventCount":0,"eventTypes":["unrelated_event"],"reportCount":0,"reportKinds":[],"reportTextStored":false}'),
                (200, None, b'{"ok":true,"stored":true,"acceptedEventCount":1,"eventCount":1,"duplicateEventCount":0,"eventTypes":["reviewer_run"],"reportCount":1,"reportKinds":["summary"],"reportTextStored":false}'),
                (200, None, b'{"ok":true,"stored":true,"acceptedEventCount":1,"eventCount":1,"duplicateEventCount":0,"eventTypes":["reviewer_run"],"reportCount":0,"reportKinds":[],"reportTextStored":true}'),
            ):
                with _MockIngestServer(status=status, location=loc, response_body=resp_body) as bad_srv, self.assertLogs(cloud_telemetry._LOGGER, level=logging.WARNING) as logs:
                    em_bad = cloud_telemetry.CloudGateTelemetryEmitter(bad_srv.url, CLOUD_CRED, allow_insecure_localhost=True)
                    self.assertTrue(em_bad.emit_verdict(verdict, job_id="d-fail") and em_bad.flush(timeout=3.0))
                    self.assertEqual((em_bad.stats()["failed"], em_bad.stats()["sent"]), (1, 0), msg=f"status={status} body={resp_body!r}")
                    em_bad.close(); self.assertNotIn(CLOUD_CRED, "\n".join(logs.output))  # noqa: E702
            self.assertEqual(redir_target.received, [])
        # Partial batch acceptance, conflicting/malformed acknowledgements fail; valid 200/202/204 and idempotent duplicate responses succeed.
        for bad_ack, cnt in (
            ({"ok": True, "accepted": 1}, 2),
            ({"ok": True, "accepted": 5}, 1),
            ({"ok": True, "accepted": 1, "duplicates": 1}, 1),
            ({"ok": True, "accepted": 1, "duplicates": 1}, 2),
            ({"ok": True, "accepted": 1}, 0),
            ({"ok": True}, 1),
            ({"ok": True, "accepted": False}, 0),
            ({"ok": True, "accepted": True}, 1),
            ({"ok": True, "accepted": [1]}, 1),
            ({"ok": True, "accepted": 1, "accepted_count": 0}, 1),
            ({"ok": True, "accepted": 0, "duplicates": 1, "deduplicated": 0}, 1),
            ({"ok": True, "accepted": 1, "duplicates": "bad"}, 1),
            ({"ok": True, "accepted": 1, "duplicates": -1}, 1),
            ({"ok": True, "accepted": 1, "duplicate": 1}, 1),
            ({"ok": True, "accepted": 0, "duplicates": 1, "duplicate": 0}, 1),
            ({"ok": True, "accepted": 0, "duplicates": 1, "status": "rejected"}, 1),
            ({"ok": True, "accepted": 0, "duplicates": 1, "partial": True}, 1),
            ({"ok": True, "accepted": 0, "duplicates": 1, "rejected_events": ["ev-1"]}, 1),
            ({"ok": True, "accepted": 0, "duplicates": 1, "errorCount": 1}, 1),
            ({"ok": True, "accepted": 1, "duplicate_count": None}, 1),
            ({"ok": True, "accepted": None, "duplicates": 1}, 1),
            ({"ok": True, "accepted": 1, "rejected": {}}, 1),
            ({"ok": True, "accepted": 1, "rejected": None}, 1),
            ({"ok": True, "accepted": 1, "rejected_count": []}, 1),
            ({"ok": True, "accepted": 1, "rejected_count": None}, 1),
            ({"ok": True, "accepted": 1, "errors": {}}, 1),
            ({"ok": True, "accepted": 1, "errors": None}, 1),
            ({"ok": True, "accepted": 1, "error": None}, 1),
            ({"ok": True, "stored": False, "acceptedEventCount": 1, "eventCount": 1, "duplicateEventCount": 0}, 1),
            ({"ok": True, "stored": False}, 1),
            ({"ok": True, "stored": False}, 0),
            ({"ok": True, "stored": True}, 1),
            ({"ok": True, "stored": True}, 0),
            ({"ok": True, "stored": True, "acceptedEventCount": 1, "duplicateEventCount": 0}, 1),
            ({"ok": True, "stored": "true"}, 1),
            ({"ok": True, "stored": -1}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": 0, "eventCount": 0, "duplicateEventCount": 0}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": 1, "eventCount": 0, "duplicateEventCount": 0}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": 1, "eventCount": 2, "duplicateEventCount": 0}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": 0, "eventCount": 0, "duplicateEventCount": 1}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": 1, "eventCount": 1, "duplicateEventCount": 0}, 2),
            ({"ok": True, "stored": True, "acceptedEventCount": 1, "eventCount": 1, "duplicateEventCount": 0, "rejectedEventCount": 1}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": 1, "eventCount": 1, "duplicateEventCount": 0, "accepted": 1}, 1),
            ({"ok": True, "acceptedEventCount": 1, "eventCount": 1, "duplicateEventCount": 0}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": -1, "eventCount": 0, "duplicateEventCount": 2}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": True, "eventCount": 1, "duplicateEventCount": 0}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": 1, "eventCount": 1, "duplicateEventCount": 0}, -1),
        ):
            self.assertFalse(cloud_telemetry._ingest_response_accepted(bad_ack, event_count=cnt), msg=str((bad_ack, cnt)))
        # Shared valid_ingest_receipt enforces ok=True and non-negative int sent_event_count directly without relying on callers.
        for bad_direct, cnt in (
            ({"stored": True, "acceptedEventCount": 1, "eventCount": 1, "duplicateEventCount": 0}, 1),
            ({"ok": False, "stored": True, "acceptedEventCount": 1, "eventCount": 1, "duplicateEventCount": 0}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": 1, "eventCount": 1, "duplicateEventCount": 0}, -1),
        ):
            self.assertFalse(valid_ingest_receipt(bad_direct, sent_event_count=cnt), msg=str((bad_direct, cnt)))
        for ok_ack, cnt in (
            ({"ok": True, "accepted": 0, "duplicates": 1}, 1),
            ({"ok": True, "accepted": 0, "duplicate_count": 1}, 1),
            ({"ok": True, "status": "accepted", "accepted": 1}, 1),
            ({"ok": True, "status": "ok", "accepted": 0, "duplicates": 1}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": 1, "eventCount": 1, "duplicateEventCount": 0}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": 1, "eventCount": 0, "duplicateEventCount": 1}, 1),
            ({"ok": True, "stored": True, "acceptedEventCount": 3, "eventCount": 2, "duplicateEventCount": 1}, 3),
            ({"ok": True, "stored": True, "acceptedEventCount": 0, "eventCount": 0, "duplicateEventCount": 0}, 0),
            ({"ok": True, "stored": True, "uploadId": "u-1", "createdAt": "2026-12-30T00:00:00Z", "reportCount": 0, "reportKinds": [], "acceptedEventCount": 1, "eventCount": 1, "duplicateEventCount": 0, "eventTypes": ["reviewer_run"], "aggregateRefreshStatus": "complete", "reportTextStored": False}, 1),
            ({"ok": True, "stored": True, "uploadId": "u-2", "createdAt": "2026-12-30T00:00:00Z", "reportCount": 0, "reportKinds": [], "acceptedEventCount": 1, "eventCount": 0, "duplicateEventCount": 1, "eventTypes": [], "aggregateRefreshStatus": "not_needed", "reportTextStored": False}, 1),
        ):
            self.assertTrue(cloud_telemetry._ingest_response_accepted(ok_ack, event_count=cnt), msg=str((ok_ack, cnt)))
        for ok_status, ok_body in (
            (204, b""),
            (200, b'{"ok":true,"accepted":1,"rejected":[],"rejected_count":0,"errors":[]}'),
            (200, b'{"ok":true,"stored":true,"acceptedEventCount":1,"eventCount":1,"duplicateEventCount":0,"eventTypes":["reviewer_run"],"reportCount":0,"reportKinds":[],"aggregateRefreshStatus":"complete","reportTextStored":false}'),
            (200, b'{"ok":true,"stored":true,"acceptedEventCount":1,"eventCount":0,"duplicateEventCount":1,"eventTypes":[],"reportCount":0,"reportKinds":[],"aggregateRefreshStatus":"not_needed","reportTextStored":false}'),
            (202, b'{"ok":true,"stored":1}'),
        ):
            with _MockIngestServer(status=ok_status, response_body=ok_body) as ok_srv:
                em_ok = cloud_telemetry.CloudGateTelemetryEmitter(ok_srv.url, CLOUD_CRED, allow_insecure_localhost=True)
                self.assertTrue(em_ok.emit_verdict(verdict, job_id="d-ok") and em_ok.flush(timeout=3.0))
                self.assertEqual((em_ok.stats()["sent"], em_ok.stats()["failed"]), (1, 0), msg=f"status={ok_status} body={ok_body!r}")
                em_ok.close()
        gate = threading.Event()
        em_q = cloud_telemetry.CloudGateTelemetryEmitter("https://codemower.com/api/ingest", CLOUD_CRED, max_queue_size=1)
        with mock.patch.object(em_q, "_post", side_effect=lambda _p: (gate.wait(2.0), True)[1]):
            self.assertTrue(em_q.emit_verdict(verdict, job_id="q1")); time.sleep(0.03)  # noqa: E702
            self.assertEqual((em_q.emit_verdict(verdict, job_id="q2"), em_q.emit_verdict(verdict, job_id="q3"), em_q.stats()["dropped"]), (True, False, 1))
            gate.set(); self.assertTrue(em_q.flush(timeout=3.0)); em_q.close()  # noqa: E702

    def test_worker_pre_truncation_severity_counts_and_400_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, sha = _create_remote_bare_repo(root, pr_number=81)
            seed = root / "seed"; pol = seed / ".code-mower" / "policy.yml"; pol.parent.mkdir(parents=True, exist_ok=True)  # noqa: E702
            pol.write_text("version: 2\npreset: team\n", encoding="utf-8")
            _git(seed, "add", ".code-mower/policy.yml"); _git(seed, "commit", "-m", "policy"); _git(seed, "push", "origin", "HEAD:refs/heads/main")  # noqa: E702
            base_sha, mirrors = _git(seed, "rev-parse", "HEAD"), worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri())
            raw_findings = [{"severity": "P0", "title": "Auth bypass", "file": "hello.txt", "line": 1}, {"severity": "P2", "title": "Style note", "file": "hello.txt", "line": 1}]
            fake_res = type("_R", (), {"repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "parsed": type("_P", (), {"findings": raw_findings, "blocker_severities": frozenset({"P0", "P1"})})()})()
            pr_meta = {"base": {"ref": "main", "sha": base_sha, "repo": {"default_branch": "main"}}, "head": {"sha": sha}}
            with mirrors.checkout("acme/demo", pr_number=81, head_sha=sha, worktree_root=root) as wt:
                v_out, v_def = root / "v.json", root / "v-def.json"
                with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=pr_meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=base_sha), mock.patch.object(claude_audit_pr, "audit_pr", return_value=fake_res), mock.patch.dict(os.environ, {"CLAUDE_AUDIT_MODEL": "claude-opus-4-6", "CLAUDE_AUDIT_EFFORT": "medium"}, clear=False):
                    self.assertEqual(worker._exec_lane_job_with_token("claude", token="tok-1", gh_cfg=None, repo="acme/demo", pr_number=81, head_sha=sha, repo_path=wt, verdict_out=v_out), 0)
                with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=pr_meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=base_sha), mock.patch.object(claude_audit_pr, "audit_pr", return_value=fake_res), mock.patch("code_mower.effort_tier.resolve_trusted_effort_for_git_diff", return_value=None), mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("CLAUDE_AUDIT_EFFORT", None)
                    self.assertEqual(worker._exec_lane_job_with_token("claude", token="tok-1", gh_cfg=None, repo="acme/demo", pr_number=81, head_sha=sha, repo_path=wt, verdict_out=v_def), 0)
            art, art_def = json.loads(v_out.read_text(encoding="utf-8")), json.loads(v_def.read_text(encoding="utf-8"))
            self.assertEqual((len(art["findings"]), art["findings_total"], art["severity_counts"], sum(art["severity_counts"].values()), art["model"], art["effort"], art_def["effort"], art["duration_seconds"] >= 0.0), (1, 1, {"P0": 1, "P1": 0, "P2": 0, "P3": 0}, 1, "claude-opus-4-6", "medium", claude_audit_pr.DEFAULT_CLAUDE_EFFORT, True))
            # Execution timing / model / effort telemetry must not alter the canonical verdict digest or Check Run dedup payload.
            self.assertEqual(art["digest"], art_def["digest"])
            d_a, d_b = root / "dedup-a", root / "dedup-b"
            d_a.mkdir(); d_b.mkdir()  # noqa: E702
            base_art = {k: v for k, v in art.items() if k not in {"digest", "duration_seconds", "model", "effort", "severity_counts"}}
            (d_a / "verdict.json").write_text(json.dumps({**base_art, "duration_seconds": 1.111, "model": "claude-opus-4-6", "effort": "medium", "severity_counts": {"P0": 1, "P1": 0, "P2": 0, "P3": 0}}), encoding="utf-8")
            (d_b / "verdict.json").write_text(json.dumps({**base_art, "duration_seconds": 9.876, "model": "claude-sonnet-4-6", "effort": "high"}), encoding="utf-8")
            p_a = worker._parse_verdict_artifact(d_a, repo="acme/demo", pr_number=81, head_sha=sha, lane="claude")
            p_b = worker._parse_verdict_artifact(d_b, repo="acme/demo", pr_number=81, head_sha=sha, lane="claude")
            self.assertEqual((p_a.digest, p_a.digest, p_a.to_check_run_payload()), (art["digest"], p_b.digest, p_b.to_check_run_payload()))
            # Pre-truncation severity counts stay exact and match findings_count when >10 findings are truncated.
            many_dir = root / "many"; many_dir.mkdir()  # noqa: E702
            many_findings = [{"severity": "P0", "title": "Crit", "file": "hello.txt", "line": 1}, *[{"severity": "P2", "title": f"Note {i}", "file": "hello.txt", "line": i + 2} for i in range(11)]]
            (many_dir / "verdict.json").write_text(json.dumps({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings": many_findings, "findings_total": 12, "severity_counts": {"P0": 1, "P1": 0, "P2": 11, "P3": 0}}), encoding="utf-8")
            parsed_many = worker._parse_verdict_artifact(many_dir, repo="acme/demo", pr_number=81, head_sha=sha, lane="codex")
            self.assertEqual((parsed_many.findings_count, len(parsed_many.findings or ()), parsed_many.findings_truncated, dict(parsed_many.severity_counts or {})), (12, 10, True, {"P0": 1, "P1": 0, "P2": 11, "P3": 0}))
            # Truncated metadata-only, structured, and legacy comment artifacts must never promote truncated slices to exact totals (#1616).
            tmeta_dir = root / "tmeta"; tmeta_dir.mkdir()  # noqa: E702
            legacy_12_bullets = "\n".join(f"- [P2] Issue {i} -- src/f{i}.py:{i}" for i in range(1, 13)) + "\n"
            legacy_header_2 = "Findings: P0=1, P1=1, P2=3, P3=0\n- [P0] Crit -- src/a.py:1\n- [P1] High -- src/b.py:2\n... and 3 more\n"
            for payload_meta, expected_cnt, expected_sev in (
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "findings_truncated": True, "findings_total": 1, "findings": [many_findings[0]], "severity_counts": {"P0": 1, "P1": 0, "P2": 0, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_truncated": True, "findings_total": 1, "findings": [many_findings[0]], "severity_counts": {"P0": 1, "P1": 0, "P2": 0, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_truncated": True, "findings": many_findings}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "diff_truncated": True, "findings_total": 1, "findings": [many_findings[0]], "severity_counts": {"P0": 1, "P1": 0, "P2": 0, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "diff_truncated": True, "findings_total": 1, "findings": [many_findings[0]], "severity_counts": {"P0": 1, "P1": 0, "P2": 0, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_truncated": True, "findings_total": 12, "findings": [many_findings[0]], "severity_counts": {"P0": 1, "P1": 0, "P2": 11, "P3": 0}}, 12, {"P0": 1, "P1": 0, "P2": 11, "P3": 0}),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "comment_body": legacy_12_bullets}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_truncated": True, "findings_total": 12, "comment_body": legacy_12_bullets, "severity_counts": {"P0": 0, "P1": 0, "P2": 12, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_truncated": True, "comment_body": legacy_header_2}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "comment_body": legacy_header_2}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings": [], "comment_body": legacy_header_2}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "comment_body": legacy_header_2, "severity_counts": {"P0": 1, "P1": 1, "P2": 3, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "findings_total": 12, "comment_body": legacy_12_bullets, "severity_counts": {"P0": 0, "P1": 0, "P2": 12, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "comment_body": legacy_header_2, "severity_counts": {"P0": 1, "P1": 1, "P2": 3, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_truncated": True, "findings_total": 5, "findings": [many_findings[0]], "severity_counts": {"P0": 1, "P1": 0, "P2": 11, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_total": 1, "findings": [many_findings[0]], "severity_counts": {"P0": 1, "P1": 0, "P2": 11, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "findings_truncated": True, "findings_total": 5, "findings": [many_findings[0]], "severity_counts": {"P0": 1, "P1": 0, "P2": 11, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_truncated": True, "findings_total": 12, "findings": [many_findings[0]], "severity_counts": {"P0": 1, "P1": 0, "P2": 4, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_truncated": True, "findings_total": 12, "findings": [many_findings[0]], "severity_counts": {"P0": 0, "P1": 0, "P2": 12, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_truncated": True, "findings_total": 1, "findings": [many_findings[0]], "severity_counts": {"P0": 1, "P1": 0, "P2": 11, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_truncated": True, "findings": [many_findings[0]], "severity_counts": {"P0": 0, "P1": 0, "P2": 12, "P3": 0}}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "findings": []}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "findings": ["bad"], "findings_truncated": True, "findings_total": 1}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "PASS", "findings_truncated": True, "findings_total": 1}, None, None),
                ({"lane_id": "codex", "repo": "acme/demo", "pr_number": 81, "head_sha_start": sha, "head_sha_end": sha, "verdict": "BLOCKED", "include_structured_findings": True, "findings_total": 12, "comment_body": legacy_header_2, "severity_counts": {"P0": 1, "P1": 1, "P2": 10, "P3": 0}}, 12, {"P0": 1, "P1": 1, "P2": 10, "P3": 0}),
            ):
                (tmeta_dir / "verdict.json").write_text(json.dumps(payload_meta), encoding="utf-8")
                parsed_tm = worker._parse_verdict_artifact(tmeta_dir, repo="acme/demo", pr_number=81, head_sha=sha, lane="codex")
                self.assertEqual((parsed_tm.findings_count, dict(parsed_tm.severity_counts) if parsed_tm.severity_counts is not None else None), (expected_cnt, expected_sev))
            script = f"import json, os, pathlib; pathlib.Path(os.environ['CODE_MOWER_WORKER_VERDICT_PATH']).write_text(json.dumps({{'lane_id': 'codex', 'repo': 'acme/demo', 'pr_number': 81, 'head_sha_start': {sha!r}, 'head_sha_end': {sha!r}, 'verdict': 'PASS', 'findings': []}}))"
            job = {"lease_token": "l-tel-1", "repo": "acme/demo", "pr_number": 81, "head_sha": sha, "lane": "codex"}
            with _MockControlPlane(cred=WORKER_CRED, jobs=[]) as cp:
                res = worker.run_job(job, client=worker.WorkerControlPlaneClient(cp.url, WORKER_CRED, allow_insecure_localhost=True), mirror_manager=mirrors, worker_id="w-tel", worker_env={worker.WORKER_TOKEN_ENV_KEY: WORKER_CRED, "CODEX_MODEL": "gpt-5.4", "CODE_MOWER_CODEX_EFFORT": "high"}, heartbeat_interval_seconds=5.0, command_builder=lambda _l, **_kw: [sys.executable, "-P", "-c", script], source_home=root / "empty")
                posted = [b for p, b in cp.requests if p == "/audit-verdicts"][0]
                self.assertEqual((res.status, res.verdict, posted["model"], "effort" in posted, posted["severity_counts"], posted["duration_seconds"] >= 0.0), ("completed", "pass", "gpt-5.4", False, {"P0": 0, "P1": 0, "P2": 0, "P3": 0}, True))
            # Telemetry-only 400 fallback preserves structured findings for intermediate control planes.
            blk_script = f"import json, os, pathlib; pathlib.Path(os.environ['CODE_MOWER_WORKER_VERDICT_PATH']).write_text(json.dumps({{'lane_id': 'codex', 'repo': 'acme/demo', 'pr_number': 81, 'head_sha_start': {sha!r}, 'head_sha_end': {sha!r}, 'verdict': 'BLOCKED', 'include_structured_findings': True, 'findings': [{{'severity': 'P1', 'title': 'Defect', 'file': 'hello.txt', 'line': 1}}]}}))"
            seen_posts: list[dict[str, Any]] = []
            class _LegacyCP:
                def heartbeat(self, *_a: Any, **_k: Any) -> dict[str, Any]: return {"ok": True, "cancelled": False}  # noqa: E704
                def submit_verdict(self, payload: dict[str, Any]) -> dict[str, Any]:
                    seen_posts.append(dict(payload))
                    if "duration_seconds" in payload: raise worker.WorkerControlPlaneError("legacy 400", status_code=400)  # noqa: E701
                    return {"ok": True}
            res_fb = worker.run_job(job, client=_LegacyCP(), mirror_manager=mirrors, worker_id="w-tel", worker_env={worker.WORKER_TOKEN_ENV_KEY: WORKER_CRED, "CODEX_MODEL": "gpt-5.4"}, heartbeat_interval_seconds=5.0, command_builder=lambda _l, **_kw: [sys.executable, "-P", "-c", blk_script], source_home=root / "empty")  # type: ignore[arg-type]
            self.assertEqual((res_fb.status, len(seen_posts), "duration_seconds" in seen_posts[0], "duration_seconds" in seen_posts[1], "findings" in seen_posts[1]), ("completed", 2, True, False, True))

    def test_worker_api_non_blocking_telemetry_end_to_end(self) -> None:
        rec = _make_reconciler(check_runs=[])
        with GateStateStore(":memory:") as store, _MockIngestServer(delay=0.25) as ingest:
            em = cloud_telemetry.CloudGateTelemetryEmitter(ingest.url, CLOUD_CRED, allow_insecure_localhost=True)
            cb = worker_api.wire_state_store(rec, store, None, trusted_lanes=("codex", "claude"))
            store.enqueue_job(AuditDispatchKey("acme/widget", 90, SHA, "codex"))
            job_ok = store.claim_job("w1", ["codex"]); assert job_ok is not None  # noqa: E702
            raw_ok = json.dumps({"lease_token": job_ok["lease_token"], "worker_id": "w1", "repo": "acme/widget", "pr_number": 90, "head_sha": SHA, "lane": "codex", "verdict": "pass", "digest": DIGEST, "summary": "Clean", "findings_count": 0, "duration_seconds": 3.5, "model": "gpt-5.4", "effort": "low", "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0}}).encode()
            t0 = time.monotonic()
            st_ok, _ = worker_api.handle_audit_verdict([compute_webhook_signature(raw_ok, WORKER_CRED)], raw_ok, reconciler=rec, audit_verdict_secret="", worker_token=WORKER_CRED, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=cb, telemetry_emitter=em)
            self.assertLess(time.monotonic() - t0, 0.2)
            # Forced audit retry on the exact same (repo, pr, head_sha, lane) emits a distinct event_id without leaking lease_token.
            store.enqueue_job(AuditDispatchKey("acme/widget", 90, SHA, "codex"), force_retry=True)
            job_retry = store.claim_job("w1", ["codex"]); assert job_retry is not None  # noqa: E702
            raw_retry = json.dumps({"lease_token": job_retry["lease_token"], "worker_id": "w1", "repo": "acme/widget", "pr_number": 90, "head_sha": SHA, "lane": "codex", "verdict": "pass", "digest": DIGEST, "summary": "Clean", "findings_count": 0, "duration_seconds": 3.5, "model": "gpt-5.4", "effort": "low", "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0}}).encode()
            self.assertEqual(worker_api.handle_audit_verdict([compute_webhook_signature(raw_retry, WORKER_CRED)], raw_retry, reconciler=rec, audit_verdict_secret="", worker_token=WORKER_CRED, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=cb, telemetry_emitter=em)[0], 202)
            store.enqueue_job(AuditDispatchKey("acme/widget", 91, SHA, "claude"))
            for _ in range(2):
                j_err = store.claim_job("w1", ["claude"]); assert j_err is not None  # noqa: E702
                raw_err = json.dumps({"lease_token": j_err["lease_token"], "worker_id": "w1", "repo": "acme/widget", "pr_number": 91, "head_sha": SHA, "lane": "claude", "infra_error": True, "error_code": "executor_timeout"}).encode()
                self.assertEqual(worker_api.handle_audit_verdict([compute_webhook_signature(raw_err, WORKER_CRED)], raw_err, reconciler=rec, audit_verdict_secret="", worker_token=WORKER_CRED, state_store=store, trusted_lanes=("claude",), audit_dispatch_ledger=None, on_audit_verdict=cb, telemetry_emitter=em)[0], 202)
            # Legacy retries produce deterministic identical event_ids (no double-counting).
            raw_leg = json.dumps({"repo": "acme/widget", "pr_number": 90, "head_sha": SHA, "lane": "codex", "verdict": "pass", "digest": DIGEST, "summary": "Legacy ok", "findings_count": 0}).encode()
            for _ in range(2):
                self.assertEqual(worker_api.handle_audit_verdict([compute_webhook_signature(raw_leg, "leg-sec")], raw_leg, reconciler=rec, audit_verdict_secret="leg-sec", worker_token=WORKER_CRED, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=lambda _v: None, telemetry_emitter=em)[0], 202)
            # Unknown findings_count on metadata-only blocked verdict stays NULL in audit_jobs (never coerced to 0).
            store.enqueue_job(AuditDispatchKey("acme/widget", 92, SHA, "codex"))
            j_unk = store.claim_job("w1", ["codex"]); assert j_unk is not None  # noqa: E702
            raw_unk = json.dumps({"lease_token": j_unk["lease_token"], "worker_id": "w1", "repo": "acme/widget", "pr_number": 92, "head_sha": SHA, "lane": "codex", "verdict": "blocked", "digest": DIGEST, "summary": "Truncated metadata only"}).encode()
            self.assertEqual(worker_api.handle_audit_verdict([compute_webhook_signature(raw_unk, WORKER_CRED)], raw_unk, reconciler=rec, audit_verdict_secret="", worker_token=WORKER_CRED, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=cb, telemetry_emitter=em)[0], 202)
            unk_row = store._conn_or_raise().execute("SELECT status, verdict, findings_count FROM audit_jobs WHERE dispatch_id=?", (j_unk["dispatch_id"],)).fetchone()
            self.assertEqual(tuple(unk_row), ("completed", "blocked", None))
            # Rejected truncated findings_count/severity_counts must not be exported to Cloud Telemetry (#1616).
            trunc_finding = {"finding_id": "F1", "severity": "P1", "file": "src/app.py", "line": 12, "title": "Null dereference on empty body"}
            for pr_rej, extra_rej in (
                (93, {"findings_count": 1, "severity_counts": {"P0": 1, "P1": 1, "P2": 10, "P3": 0}}),
                (94, {"severity_counts": {"P0": 0, "P1": 1, "P2": 0, "P3": 0}}),
                (95, {"severity_counts": {"P0": 1, "P1": 0, "P2": 11, "P3": 0}}),
                (96, {"findings_truncated": False, "findings_count": 12, "severity_counts": {"P0": 1, "P1": 1, "P2": 10, "P3": 0}}),
            ):
                store.enqueue_job(AuditDispatchKey("acme/widget", pr_rej, SHA, "codex"))
                j_rej = store.claim_job("w1", ["codex"]); assert j_rej is not None  # noqa: E702
                raw_rej = json.dumps({"lease_token": j_rej["lease_token"], "worker_id": "w1", "repo": "acme/widget", "pr_number": pr_rej, "head_sha": SHA, "lane": "codex", "verdict": "blocked", "digest": DIGEST, "summary": "Blocked truncated", "findings": [trunc_finding], "findings_truncated": True, **extra_rej}).encode()
                self.assertEqual(worker_api.handle_audit_verdict([compute_webhook_signature(raw_rej, WORKER_CRED)], raw_rej, reconciler=rec, audit_verdict_secret="", worker_token=WORKER_CRED, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=cb, telemetry_emitter=em)[0], 202)
            broken = type("_Broken", (), {"emit_verdict": staticmethod(lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))})()
            st_leg, _ = worker_api.handle_audit_verdict([compute_webhook_signature(raw_leg, "leg-sec")], raw_leg, reconciler=rec, audit_verdict_secret="leg-sec", worker_token=WORKER_CRED, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=lambda _v: None, telemetry_emitter=broken)
            self.assertEqual((st_ok, st_leg, em.flush(timeout=5.0)), (202, 202, True))
            em.close()
        events = [body["events"][0] for _, body in ingest.received]
        self.assertEqual(([e["status"] for e in events], len({e["event_id"] for e in events[:4]}), events[4]["event_id"] == events[5]["event_id"], events[0]["tool"]["model"], events[0]["metrics"]["duration_seconds"], events[0]["dimensions"]["effort"], events[2]["dimensions"]["error_code"], events[6]["metrics"], events[6]["dimensions"]["finding_count_source"], [(e["metrics"], e["dimensions"]["finding_count_source"], e["dimensions"]["severity_count_source"]) for e in events[7:10]], events[10]["metrics"], events[10]["dimensions"]["severity_count_source"]), (["pass", "pass", "error", "error", "pass", "pass", "blocked", "blocked", "blocked", "blocked", "blocked"], 4, True, "gpt-5.4", 3.5, "low", "executor_timeout", {}, "unavailable", [({}, "unavailable", "unavailable")] * 3, {"finding_count": 12, "p0_count": 1, "p1_count": 1, "p2_count": 10, "p3_count": 0}, "structured"))
        self.assertNotIn(job_retry["lease_token"], json.dumps(ingest.received))

if __name__ == "__main__": unittest.main()  # noqa: E701
