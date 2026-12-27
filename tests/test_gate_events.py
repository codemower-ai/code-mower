"""Tests for Cloud Gate -> codemower.com internal gate events emitter."""
from __future__ import annotations

import json, sys, threading, time, unittest  # noqa: E401
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path: sys.path.insert(0, str(ROOT / "src"))  # noqa: E701

from code_mower.github_app import GitHubAPIError, GitHubAppClient, InstallationTokenProvider, Reconciler, cli as github_app_cli, gate_events, policy_parity  # noqa: E402
from code_mower.github_app.webhook import compute_webhook_signature  # noqa: E402
from tests.test_github_app import FakeGitHubServer, _dummy_signer, _make_config  # noqa: E402
from tests.test_github_app_auto_merge import _AutoMergeServer, _make_client, _policy  # noqa: E402

REPO, SHA = "acme/widget", "a" * 40
GATE_HMAC_KEY, WEBHOOK_HMAC_KEY = "test-gate-s2s-secret-0123456789", "whsec_gate_events_test"


class _MockGateEventsServer:
    def __init__(self, *, status: int = 200, delay: float = 0.0, location: str | None = None, response_body: bytes | None = None) -> None:
        self.status, self.delay, self.location, self.response_body = status, delay, location, response_body
        self.received: list[tuple[str, dict[str, str], bytes, dict[str, Any]]] = []
        self._lock, parent = threading.Lock(), self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None: return  # noqa: A002, E704
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if parent.delay > 0: time.sleep(parent.delay)  # noqa: E701
                with parent._lock: parent.received.append((self.path, {k.lower(): v for k, v in self.headers.items()}, raw, json.loads(raw.decode("utf-8")) if raw else {}))  # noqa: E701
                self.send_response(parent.status)
                if parent.location: self.send_header("Location", parent.location)  # noqa: E701
                out = parent.response_body if parent.response_body is not None else (b'{"ok":true}' if 200 <= parent.status < 300 else b'{"ok":false}')
                self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)  # noqa: E702
            do_GET = do_POST  # noqa: N815
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url, self._thread = f"http://127.0.0.1:{self._server.server_port}/api/internal/gate/events", threading.Thread(target=self._server.serve_forever, daemon=True)
    def __enter__(self) -> _MockGateEventsServer: self._thread.start(); return self  # noqa: E702, E704
    def __exit__(self, *_exc: object) -> None: self._server.shutdown(); self._server.server_close(); self._thread.join(timeout=2.0)  # noqa: E702, E704


class GateEventsTests(unittest.TestCase):
    def test_hmac_signature_and_env_endpoint_derivation(self) -> None:
        self.assertEqual(gate_events.compute_gate_request_signature(GATE_HMAC_KEY, 1766800000, "POST", "/api/internal/gate/events", '{"event_kind":"pr_lifecycle","pr_number":42}'), "sha256=ba85258fb05b6299343afa9208c176c49c1859e11d0d452c8f7b8a598ec6bc3b")
        sec, ep, cloud = gate_events.GATE_S2S_SECRET_ENV, gate_events.GATE_EVENTS_ENDPOINT_ENV, gate_events.CLOUD_ENDPOINT_ENV
        for env in ({}, {ep: "https://codemower.com/api/internal/gate/events"}, {sec: GATE_HMAC_KEY}, {sec: GATE_HMAC_KEY, ep: "http://codemower.com/api/internal/gate/events"}, {sec: GATE_HMAC_KEY, ep: "https://u:p@codemower.com/api/internal/gate/events"}, {sec: GATE_HMAC_KEY, ep: "https://codemower.com/api/internal/gate/events?x=1"}, {sec: GATE_HMAC_KEY, ep: "https://codemower.com/api/../internal/gate/events"}, {sec: "bad key", ep: "https://codemower.com/api/internal/gate/events"}):
            self.assertIsNone(gate_events.GateEventEmitter.from_env(env))
        for env, expected in (({sec: GATE_HMAC_KEY, ep: "https://codemower.com/api/internal/gate/events"}, "https://codemower.com/api/internal/gate/events"), ({sec: GATE_HMAC_KEY, cloud: "https://codemower.com/api/ingest"}, "https://codemower.com/api/internal/gate/events"), ({sec: GATE_HMAC_KEY, cloud: "https://codemower.com/prefix/api/ingest/"}, "https://codemower.com/prefix/api/internal/gate/events"), ({sec: GATE_HMAC_KEY, cloud: "https://codemower.com"}, "https://codemower.com/api/internal/gate/events"), ({sec: GATE_HMAC_KEY, ep: "http://127.0.0.1:3000/api/internal/gate/events"}, "http://127.0.0.1:3000/api/internal/gate/events")):
            em = gate_events.GateEventEmitter.from_env(env)
            assert em is not None
            self.assertEqual(em.endpoint, expected)
            em.close()

    def test_payload_builders_and_forbidden_key_stripping(self) -> None:
        for st, reasons, want in (("success", ("gate_passed",), "ready"), ("pending", ("protected_path_owner_approval_required",), "needs_you"), ("failure", ("test_integrity_guard_triggered",), "needs_you"), ("failure", ("audit_blocked",), "needs_fix"), ("pending", ("audit_pending",), "waiting")):
            self.assertEqual(gate_events.map_verdict_to_gate_state(st, reasons), want)
        ev = gate_events.build_gate_evaluation_event(installation_id=1001, repository_id=2002, pr_number=42, head_sha=SHA.upper(), gate_state="needs_fix", enforcement_mode="enforce", policy_preset="solo", delivery_id="deliv-1", event_at="2026-12-27T05:00:00Z", check_run_url="https://github.com/acme/widget/runs/9", lane_summaries=[{"lane_id": "codex", "status": "blocked", "freshness": "fresh", "head_sha": SHA, "findings_count": 2, "p1_count": 2, "diff": "STRIP", "raw_findings": ["x"]}])
        ev_retry = gate_events.build_gate_evaluation_event(installation_id=1001, repository_id=2002, pr_number=42, head_sha=SHA, gate_state="needs_fix", enforcement_mode="enforce", policy_preset="solo", delivery_id="deliv-1", event_at="2026-12-27T05:05:00Z", lane_summaries=[{"lane_id": "codex", "status": "blocked", "freshness": "fresh", "head_sha": SHA, "findings_count": 2, "p1_count": 2}])
        self.assertEqual(ev["idempotency_key"], ev_retry["idempotency_key"])
        self.assertNotEqual(gate_events.build_gate_evaluation_event(installation_id=1001, repository_id=2002, pr_number=42, head_sha=SHA, gate_state="ready", enforcement_mode="enforce", event_at="2026-12-27T05:00:00Z", source="poll")["idempotency_key"], gate_events.build_gate_evaluation_event(installation_id=1001, repository_id=2002, pr_number=42, head_sha=SHA, gate_state="ready", enforcement_mode="enforce", event_at="2026-12-27T05:05:00Z", source="poll")["idempotency_key"])
        self.assertEqual((ev["schema_version"], ev["evaluation_kind"], ev["head_sha"], set(ev["lane_summaries"][0])), ("code_mower.gateEvent.v1", "live_enforced", SHA, {"lane_id", "status", "freshness", "head_sha", "findings_count", "p1_count"}))
        self.assertIsNone(gate_events.find_forbidden_content_key(ev))
        self.assertEqual(gate_events.build_pr_lifecycle_event(installation_id=1001, repository_id=2002, pr_number=42, pr_state="merged", event_at="2026-12-27T05:01:00Z"), {"schema_version": "code_mower.gateEvent.v1", "event_kind": "pr_lifecycle", "installation_id": 1001, "repository_id": 2002, "pr_number": 42, "pr_state": "merged", "event_at": "2026-12-27T05:01:00Z"})
        self.assertEqual(gate_events.find_forbidden_content_key({"nested": [{"patch": "x"}]}), "nested[0].patch")
        self.assertEqual(gate_events.find_forbidden_content_key({"lane_summaries": ({"diff": "x"},)}), "lane_summaries[0].diff")
        lanes_excl = gate_events.build_lane_summaries_from_verdicts({"codex": "pass", "claude": "blocked"}, ("needs-codex-audit", "needs-devin-audit", "needs-arbitrary-secret-audit"), SHA, lambda s: s, is_excluded=lambda lane: lane in {"codex", "claude"})
        self.assertEqual([(item["lane_id"], item["status"]) for item in lanes_excl], [("claude", "blocked"), ("codex", "excluded"), ("devin", "pending")])

    def test_emitter_delivery_fail_open_redirects_and_queue_bound(self) -> None:
        with _MockGateEventsServer() as ok_srv:
            em = gate_events.GateEventEmitter(ok_srv.url, GATE_HMAC_KEY, clock=lambda: 1766800000.0)
            self.assertFalse(em.enqueue({"schema_version": "code_mower.gateEvent.v1", "diff": "nope"}))
            self.assertFalse(em.enqueue({"schema_version": "code_mower.gateEvent.v1", "lane_summaries": ({"diff": "tuple-bypass"},)}))
            self.assertFalse(em.enqueue({"schema_version": "code_mower.gateEvent.v1", "body": "arbitrary-prose"}))
            self.assertFalse(em.emit_gate_evaluation(installation_id=1001, repository_id=2002, pr_number=7, head_sha=SHA, gate_state="ready", enforcement_mode="enforce", delivery_id="gh" + "p_" + "a" * 36))
            self.assertTrue(em.emit_pr_lifecycle(installation_id=1001, repository_id=2002, pr_number=7, pr_state="open", event_at="2026-12-27T05:00:00Z"))
            self.assertTrue(em.flush(timeout=3.0))
            em.close()
            self.assertEqual((em.stats()["sent"], em.stats()["dropped"]), (1, 4))
            path, hdrs, raw, body = ok_srv.received[0]
            self.assertEqual((path, body["event_kind"], hdrs["x-codemower-timestamp"], hdrs["x-codemower-signature-256"]), ("/api/internal/gate/events", "pr_lifecycle", "1766800000", gate_events.compute_gate_request_signature(GATE_HMAC_KEY, 1766800000, "POST", path, raw)))
            self.assertNotIn("authorization", hdrs)
        with _MockGateEventsServer() as redir_target, _MockGateEventsServer(status=302, location=redir_target.url) as redir_srv:
            em = gate_events.GateEventEmitter(redir_srv.url, GATE_HMAC_KEY, timeout_seconds=0.5)
            self.assertTrue(em.emit_pr_lifecycle(installation_id=1001, repository_id=2002, pr_number=8, pr_state="closed", event_at="2026-12-27T05:00:00Z"))
            self.assertTrue(em.flush(timeout=3.0))
            em.close()
            self.assertEqual((em.stats()["sent"], em.stats()["failed"], len(redir_target.received)), (0, 1, 0))
        for kwargs in ({"status": 500}, {"status": 200, "response_body": b""}, {"status": 200, "response_body": b'{"ok":false}'}, {"status": 200, "delay": 0.4}):
            with _MockGateEventsServer(**kwargs) as bad_srv:
                em = gate_events.GateEventEmitter(bad_srv.url, GATE_HMAC_KEY, timeout_seconds=0.1)
                self.assertTrue(em.emit_pr_lifecycle(installation_id=1001, repository_id=2002, pr_number=8, pr_state="closed", event_at="2026-12-27T05:00:00Z"))
                self.assertTrue(em.flush(timeout=3.0))
                em.close()
                self.assertEqual((em.stats()["sent"], em.stats()["failed"]), (0, 1))
        with _MockGateEventsServer(delay=0.2) as slow_srv:
            em = gate_events.GateEventEmitter(slow_srv.url, GATE_HMAC_KEY, max_queue_size=1, timeout_seconds=1.0)
            self.assertIn(False, [em.emit_pr_lifecycle(installation_id=1001, repository_id=2002, pr_number=i, pr_state="open", event_at="2026-12-27T05:00:00Z") for i in range(1, 5)])
            self.assertGreaterEqual(em.stats()["dropped"], 1)
            em.close(timeout=3.0)

    def test_reconciler_and_cli_wiring_smoke(self) -> None:
        with _MockGateEventsServer() as srv:
            em, gh = gate_events.GateEventEmitter(srv.url, GATE_HMAC_KEY), _AutoMergeServer()
            gh.setup_clean_pr(pr_num=7)
            rec = Reconciler(_make_client(gh), webhook_secret=WEBHOOK_HMAC_KEY, repo_policies={REPO: replace(_policy(), policy_profile="solo")}, gate_event_emitter=em, clock=gh.clock)
            self.assertEqual(rec.reconcile_pr(REPO, 7, source="poll").status, "published")
            gh.set_pr(REPO, 9, head_sha=SHA, state="open")
            for action, merged, did, ts_field, ts_val in (("opened", False, "d-open", "created_at", "2026-12-27T04:00:00Z"), ("reopened", False, "d-reopen", "updated_at", "2026-12-27T04:05:00Z"), ("closed", False, "d-close", "closed_at", "2026-12-27T04:10:00Z"), ("closed", True, "d-merge", "merged_at", "2026-12-27T04:15:00Z")):
                gh.prs[(REPO, 9)]["state"] = "closed" if action == "closed" else "open"
                raw = json.dumps({"action": action, "installation": {"id": 789012}, "repository": {"id": 101, "full_name": REPO}, "pull_request": {"number": 9, "merged": merged, ts_field: ts_val, "head": {"sha": SHA}}}).encode("utf-8")
                rec.handle_webhook({"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": did, "X-Hub-Signature-256": compute_webhook_signature(raw, WEBHOOK_HMAC_KEY)}, raw)
            for did, extra_pr in (("d-no-ts", {"merged": False}), ("d-ambig-merge", {"closed_at": "2026-12-27T04:20:00Z"})):
                raw_skip = json.dumps({"action": "closed", "installation": {"id": 789012}, "repository": {"id": 101, "full_name": REPO}, "pull_request": {"number": 9, "head": {"sha": SHA}, **extra_pr}}).encode("utf-8")
                rec.handle_webhook({"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": did, "X-Hub-Signature-256": compute_webhook_signature(raw_skip, WEBHOOK_HMAC_KEY)}, raw_skip)
            self.assertTrue(em.flush(timeout=3.0))
            rec.close()
            pr7 = next(item[3] for item in srv.received if "event_kind" not in item[3] and item[3]["pr_number"] == 7)
            self.assertEqual((pr7["gate_state"], pr7["enforcement_mode"], pr7["evaluation_kind"], pr7["policy_preset"], {ls["lane_id"] for ls in pr7["lane_summaries"]}), ("ready", "enforce", "live_enforced", "solo", {"claude", "codex"}))
            lc_items = [item[3] for item in srv.received if item[3].get("event_kind") == "pr_lifecycle"]
            self.assertEqual([(p["pr_number"], p["pr_state"]) for p in lc_items], [(7, "merged"), (9, "open"), (9, "open"), (9, "closed"), (9, "merged")])
            self.assertEqual([p["event_at"] for p in lc_items[1:]], ["2026-12-27T04:00:00Z", "2026-12-27T04:05:00Z", "2026-12-27T04:10:00Z", "2026-12-27T04:15:00Z"])
        gh_sh = FakeGitHubServer(profile_name="shadow")
        gh_sh.set_pr(REPO, 3, head_sha=SHA, labels=("builder:antigravity", "needs-antigravity-audit", "needs-codex-audit"))
        gh_sh.set_pr(REPO, 4, head_sha=SHA, labels=("builder:codex", "needs-codex-audit", "needs-claude-audit"))
        for n in (3, 4):
            gh_sh.prs[(REPO, n)]["base"]["repo"] = {"id": 3003, "full_name": REPO, "default_branch": "main"}
        with _MockGateEventsServer() as srv_sh:
            em_sh = gate_events.GateEventEmitter(srv_sh.url, GATE_HMAC_KEY)
            rec_sh = Reconciler(GitHubAppClient(InstallationTokenProvider(_make_config(profile_name="shadow", repos=(REPO,)), transport=gh_sh.auth_transport, signer=_dummy_signer, clock=gh_sh.clock), transport=gh_sh.api_transport), gate_event_emitter=em_sh, clock=gh_sh.clock)
            self.assertEqual(rec_sh.reconcile_pr(REPO, 3, source="poll").status, "shadow_observed")
            with mock.patch.object(rec_sh.client, "list_check_runs", side_effect=GitHubAPIError("GET", "/check-runs", 500)):
                self.assertEqual(rec_sh.reconcile_pr(REPO, 3, source="poll").status, "error")
            orig_get = rec_sh.client.get_pull_request
            with mock.patch.object(rec_sh.client, "get_pull_request", side_effect=lambda r, n, **kw: (_ for _ in ()).throw(GitHubAPIError("GET", "/pulls/4", 500)) if n == 4 else orig_get(r, n, **kw)):
                self.assertEqual(rec_sh.reconcile_pr(REPO, 3, source="poll").status, "error")
            self.assertTrue(em_sh.flush(timeout=3.0))
            rec_sh.close()
            by_pr = {item[3]["pr_number"]: item[3] for item in srv_sh.received[:2]}
            self.assertEqual([(x["lane_id"], x["status"]) for x in by_pr[3]["lane_summaries"]], [("antigravity", "excluded"), ("codex", "pending")])
            self.assertEqual([(x["lane_id"], x["status"]) for x in by_pr[4]["lane_summaries"]], [("claude", "pending"), ("codex", "excluded")])
            self.assertEqual((srv_sh.received[2][3]["gate_state"], {(item[3]["pr_number"], item[3]["gate_state"]) for item in srv_sh.received[3:]}), ("waiting", {(3, "needs_fix"), (4, "needs_fix")}))
            for preset in ("solo", "team", "regulated"):
                pol = policy_parity.parse_repo_policy_projection(policy_parity.export_repo_policy_projection(f"version: 2\npreset: {preset}\n"))
                self.assertEqual(pol.policy_profile, preset)
        args = github_app_cli.build_parser().parse_args(["reconcile", "--once"])
        base_env = {"CODE_MOWER_GITHUB_APP_ID": "123", "CODE_MOWER_GITHUB_APP_INSTALLATION_ID": "99001", "CODE_MOWER_GITHUB_APP_PRIVATE_KEY": "unused", "CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST": REPO}
        self.assertIsNone(github_app_cli._build_reconciler_from_args(args, env=base_env).gate_event_emitter)
        r_on = github_app_cli._build_reconciler_from_args(args, env={**base_env, gate_events.GATE_S2S_SECRET_ENV: GATE_HMAC_KEY, gate_events.CLOUD_ENDPOINT_ENV: "https://codemower.com/api/ingest"})
        assert r_on.gate_event_emitter is not None
        self.assertEqual(r_on.gate_event_emitter.endpoint, "https://codemower.com/api/internal/gate/events")
        r_on.close()


if __name__ == "__main__":
    unittest.main()
