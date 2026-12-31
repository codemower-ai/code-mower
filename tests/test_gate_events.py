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
from code_mower.github_app.audit_dispatch import AuditDispatchKey  # noqa: E402
from code_mower.github_app.state_store import GateStateStore  # noqa: E402
from code_mower.github_app.webhook import compute_webhook_signature  # noqa: E402
from code_mower.github_app import worker_api  # noqa: E402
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
            rec = Reconciler(_make_client(gh), webhook_secret=WEBHOOK_HMAC_KEY, repo_policies={REPO: replace(_policy(), policy_profile="solo")}, trusted_audit_app_slugs=("code-mower-app",), gate_event_emitter=em, clock=gh.clock)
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
        gh_sh.set_pr(REPO, 5, head_sha=SHA, labels=("builder:claude", "needs-claude-audit", "needs-codex-audit"))
        for n in (3, 4, 5):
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
            by_pr = {item[3]["pr_number"]: item[3] for item in srv_sh.received[:3]}
            self.assertEqual([(x["lane_id"], x["status"]) for x in by_pr[3]["lane_summaries"]], [("antigravity", "excluded"), ("codex", "pending")])
            self.assertEqual([(x["lane_id"], x["status"]) for x in by_pr[4]["lane_summaries"]], [("claude", "pending"), ("codex", "excluded")])
            self.assertEqual([(x["lane_id"], x["status"]) for x in by_pr[5]["lane_summaries"]], [("claude", "excluded"), ("codex", "pending")])
            # Primary error emits waiting for PR #3; failed peer PR #4 is NOT emitted, while verified PR #3 and PR #5 ARE emitted.
            self.assertEqual(srv_sh.received[3][3]["gate_state"], "waiting")
            self.assertEqual({(item[3]["pr_number"], item[3]["gate_state"]) for item in srv_sh.received[4:]}, {(3, "needs_fix"), (5, "needs_fix")})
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

    def test_exact_verdicts_enforce_allowlist_and_normalize_aliases(self) -> None:
        alias_map = {"openai": "codex", "anthropic": "claude", "codex-cli": "codex"}
        norm = lambda raw: alias_map.get(raw.strip().lower(), raw.strip().lower())  # noqa: E731
        lanes = gate_events.build_lane_summaries_from_verdicts(
            {"secret-internal-bot": "pass", "human": "pass", "openai": "pass", "devin": "nonsense"},
            ("needs-codex-audit", "needs-devin-audit"),
            SHA,
            norm,
        )
        self.assertEqual([(item["lane_id"], item["status"]) for item in lanes], [("codex", "pass"), ("devin", "pending")])
        for verdicts in ({"openai": "pass", "codex": "blocked"}, {"codex": "pass", "openai": "blocked"}):
            merged = gate_events.build_lane_summaries_from_verdicts(verdicts, ("needs-codex-audit",), SHA, norm, is_excluded=lambda lane: lane == "codex")
            self.assertEqual([(item["lane_id"], item["status"]) for item in merged], [("codex", "blocked")])
        err_wins = gate_events.build_lane_summaries_from_verdicts({"openai": "pending", "codex-cli": "error", "codex": "pass"}, (), SHA, norm)
        self.assertEqual([(item["lane_id"], item["status"]) for item in err_wins], [("codex", "error")])

    def test_raw_enqueue_rejects_incomplete_and_invalid_schemas(self) -> None:
        valid_eval = gate_events.build_gate_evaluation_event(installation_id=1001, repository_id=2002, pr_number=42, head_sha=SHA, gate_state="ready", enforcement_mode="enforce", delivery_id="deliv-valid", event_at="2026-12-27T05:00:00Z")
        valid_lc = gate_events.build_pr_lifecycle_event(installation_id=1001, repository_id=2002, pr_number=42, pr_state="open", event_at="2026-12-27T05:00:00Z")
        with _MockGateEventsServer() as srv:
            em = gate_events.GateEventEmitter(srv.url, GATE_HMAC_KEY)
            self.assertFalse(em.enqueue({"schema_version": gate_events.GATE_EVENT_SCHEMA_VERSION}))
            for missing_key in gate_events.GATE_EVENT_REQUIRED_KEYS:
                incomplete = {k: v for k, v in valid_eval.items() if k != missing_key}
                self.assertFalse(em.enqueue(incomplete), f"expected rejection when missing {missing_key}")
            for missing_key in gate_events.PR_LIFECYCLE_REQUIRED_KEYS - {"schema_version", "event_kind"}:
                incomplete_lc = {k: v for k, v in valid_lc.items() if k != missing_key}
                self.assertFalse(em.enqueue(incomplete_lc), f"expected pr_lifecycle rejection when missing {missing_key}")
            bad_cases = (
                {**valid_lc, "pr_state": "draft"},
                {**valid_lc, "pr_number": True},
                {**valid_lc, "event_at": "2026-12-27T05:00:00"},
                {**valid_lc, "event_at": "2026-12-27X05:00:00Z"},
                {**valid_lc, "event_at": "20261227T05Z"},
                {**valid_lc, "event_at": "2026-12-27T05:00:00+00:99"},
                {**valid_eval, "head_sha": "short"},
                {**valid_eval, "gate_state": "bogus"},
                {**valid_eval, "enforcement_mode": "bogus"},
                {**valid_eval, "evaluation_kind": "bogus"},
                {**valid_eval, "evaluation_kind": "live_enforced", "enforcement_mode": "shadow"},
                {**valid_eval, "evaluation_kind": "live_shadow", "enforcement_mode": "enforce"},
                {**valid_eval, "event_at": "2026-12-27 05:00:00+00:00"},
                {**valid_eval, "delivery_id": "deliv-1\n"},
                {**valid_eval, "installation_id": True},
                {**valid_eval, "check_run_url": "http://insecure.example/runs/1"},
                {**valid_eval, "evaluation_kind": "historical_replay", "check_run_url": "https://github.com/acme/widget/runs/1"},
                {**valid_eval, "retry_count": -1},
                {**valid_eval, "delivery_status": "bogus"},
                {**valid_eval, "lane_summaries": [{"lane_id": "codex"}]},
                {**valid_eval, "lane_summaries": [{"lane_id": "codex", "status": "pass", "findings_count": -1}]},
                {**valid_eval, "lane_summaries": [{"lane_id": "codex", "status": "pass", "findings_count": None}]},
                {**valid_eval, "usage_telemetry": {"input_tokens": -1}},
                {**valid_eval, "usage_telemetry": {"input_tokens": True}},
                {**valid_eval, "usage_telemetry": {"input_tokens": "100"}},
                {**valid_eval, "usage_telemetry": {"provider_vendor": 123}},
                {**valid_eval, "usage_telemetry": {"model_id": ""}},
                {**valid_eval, "usage_telemetry": {"billing_mode": None}},
            )
            for bad in bad_cases:
                self.assertFalse(em.enqueue(bad), f"expected rejection for {bad!r}")
            with self.assertRaises(ValueError):
                gate_events.build_gate_evaluation_event(installation_id=1001, repository_id=2002, pr_number=42, head_sha=SHA, gate_state="ready", enforcement_mode="shadow", evaluation_kind="live_enforced")
            self.assertTrue(em.enqueue({**valid_eval, "usage_telemetry": {"input_tokens": 120, "provider_vendor": "openai"}}))
            self.assertTrue(em.enqueue(valid_lc))
            self.assertTrue(em.flush(timeout=3.0))
            em.close()
            self.assertEqual(em.stats()["sent"], 2)

    def test_coalesced_evaluation_uses_coalescing_delivery_id_not_pass1(self) -> None:
        gh = FakeGitHubServer(profile_name="shadow")
        gh.set_pr(REPO, 11, head_sha=SHA, labels=("builder:antigravity", "needs-codex-audit"))
        gh.prs[(REPO, 11)]["base"]["repo"] = {"id": 4004, "full_name": REPO, "default_branch": "main"}
        with _MockGateEventsServer() as srv:
            em = gate_events.GateEventEmitter(srv.url, GATE_HMAC_KEY)
            rec = Reconciler(GitHubAppClient(InstallationTokenProvider(_make_config(profile_name="shadow", repos=(REPO,)), transport=gh.auth_transport, signer=_dummy_signer, clock=gh.clock), transport=gh.api_transport), gate_event_emitter=em, clock=gh.clock)
            orig_list_checks = rec.client.list_check_runs

            def _run_coalesced_pair(second_source: str, second_did: str | None, first_did: str) -> list[dict[str, Any]]:
                before = len(srv.received)
                started, release, seen_calls = threading.Event(), threading.Event(), [0]

                def blocking_checks(repo: str, sha: str) -> list[dict[str, Any]]:
                    seen_calls[0] += 1
                    if seen_calls[0] == 1:
                        started.set()
                        release.wait(timeout=3.0)
                    return orig_list_checks(repo, sha)

                with mock.patch.object(rec.client, "list_check_runs", side_effect=blocking_checks):
                    res: dict[str, Any] = {}
                    t1 = threading.Thread(target=lambda: res.__setitem__("t1", rec.reconcile_pr(REPO, 11, source="webhook", delivery_id=first_did)))
                    t1.start()
                    self.assertTrue(started.wait(timeout=3.0))
                    t2 = threading.Thread(target=lambda: res.__setitem__("t2", rec.reconcile_pr(REPO, 11, source=second_source, delivery_id=second_did)))
                    t2.start()
                    key = ("4004", 11, SHA)
                    deadline = time.monotonic() + 3.0
                    while ((slot := rec.coordinator._active.get(key)) is None or not slot.dirty) and time.monotonic() < deadline:
                        time.sleep(0.002)
                    release.set()
                    t1.join(timeout=3.0)
                    t2.join(timeout=3.0)
                self.assertEqual((res["t1"].evaluation_passes, res["t2"].coalesced), (2, True))
                self.assertTrue(em.flush(timeout=3.0))
                return [item[3] for item in srv.received[before:]]

            ev_pair = _run_coalesced_pair("webhook", "deliv-pass-2", "deliv-pass-1")
            self.assertEqual([e["delivery_id"] for e in ev_pair], ["deliv-pass-1", "deliv-pass-2"])
            self.assertEqual([e["trigger_event_id"] for e in ev_pair], ["deliv-pass-1", "deliv-pass-2"])
            self.assertNotEqual(ev_pair[0]["idempotency_key"], ev_pair[1]["idempotency_key"])

            ev_poll = _run_coalesced_pair("poll", None, "deliv-only-1")
            self.assertEqual(ev_poll[0]["delivery_id"], "deliv-only-1")
            self.assertNotEqual(ev_poll[1]["delivery_id"], "deliv-only-1")
            self.assertTrue(ev_poll[1]["delivery_id"].startswith("poll:"))

            # Post-emit drift on coalesced pass 2 (active mode) must not reuse either caller's already-emitted delivery_id on retry.
            rec.close()
            gh_act = FakeGitHubServer(profile_name="active")
            gh_act.set_pr(REPO, 11, head_sha=SHA, labels=("builder:antigravity", "needs-codex-audit"))
            gh_act.prs[(REPO, 11)]["base"]["repo"] = {"id": 4004, "full_name": REPO, "default_branch": "main"}
            em_act = gate_events.GateEventEmitter(srv.url, GATE_HMAC_KEY)
            rec_act = Reconciler(GitHubAppClient(InstallationTokenProvider(_make_config(profile_name="active", repos=(REPO,)), transport=gh_act.auth_transport, signer=_dummy_signer, clock=gh_act.clock), transport=gh_act.api_transport), gate_event_emitter=em_act, clock=gh_act.clock)
            before_drift = len(srv.received)
            started_d, release_d, calls_d, drift_once = threading.Event(), threading.Event(), [0], [0]
            orig_act_checks, orig_freshness = rec_act.client.list_check_runs, rec_act._record_pr_freshness_for_policy

            def blocking_checks_drift(repo: str, sha: str) -> list[dict[str, Any]]:
                calls_d[0] += 1
                if calls_d[0] == 1:
                    started_d.set()
                    release_d.wait(timeout=3.0)
                return orig_act_checks(repo, sha)

            def drift_on_pass2(*args: Any, **kwargs: Any) -> bool:
                drift_once[0] += 1
                return False if drift_once[0] == 2 else orig_freshness(*args, **kwargs)

            with (
                mock.patch.object(rec_act.client, "list_check_runs", side_effect=blocking_checks_drift),
                mock.patch.object(rec_act, "_record_pr_freshness_for_policy", side_effect=drift_on_pass2),
            ):
                t1 = threading.Thread(target=lambda: rec_act.reconcile_pr(REPO, 11, source="webhook", delivery_id="deliv-drift-1"))
                t1.start()
                self.assertTrue(started_d.wait(timeout=3.0))
                t2 = threading.Thread(target=lambda: rec_act.reconcile_pr(REPO, 11, source="webhook", delivery_id="deliv-drift-2"))
                t2.start()
                key = ("4004", 11, SHA)
                deadline = time.monotonic() + 3.0
                while ((slot := rec_act.coordinator._active.get(key)) is None or not slot.dirty) and time.monotonic() < deadline:
                    time.sleep(0.002)
                release_d.set()
                t1.join(timeout=3.0)
                t2.join(timeout=3.0)
            self.assertTrue(em_act.flush(timeout=3.0))
            drift_dids = [item[3]["delivery_id"] for item in srv.received[before_drift:]]
            self.assertGreaterEqual(len(drift_dids), 3)
            self.assertEqual((drift_dids.count("deliv-drift-1"), drift_dids.count("deliv-drift-2")), (1, 1))
            rec_act.close()

    def test_pr_context_sanitization_validation_and_reconciler_threading(self) -> None:
        self.assertEqual(gate_events.sanitize_pr_title("  feat:\x00 add\n\tgate\u2028context  "), "feat: add gate context")
        self.assertEqual(gate_events.sanitize_pr_title("fix auth token validation"), "fix auth token validation")
        self.assertEqual(len(gate_events.sanitize_pr_title("x" * 260) or ""), 200)
        for unsafe in (None, "   ", "\x00\n", "fix auth ghp_" + "a" * 30, ("a" * 195) + "ghp_" + "b" * 30, "Bearer " + "x" * 20, "Bearer abc", "Basic dXNlcjpwYXNz", "password: hunter2", "token hunter2", "diff --git a/a.py b/a.py", "@@ -1,2 +1,2 @@ fix", "fix `secret_fn()`", "set x = 1;", "def foo(x): return x"):
            self.assertIsNone(gate_events.sanitize_pr_title(unsafe))
        ev = gate_events.build_gate_evaluation_event(installation_id=1001, repository_id=2002, pr_number=42, head_sha=SHA, gate_state="ready", enforcement_mode="enforce", delivery_id="deliv-ctx", event_at="2026-12-29T20:55:00Z", pr_title="  Fix\nPR title  ", builder_vendor="Antigravity", p2_round=2, p2_round_limit=4)
        self.assertEqual((ev["pr_title"], ev["builder_vendor"], ev["p2_round"], ev["p2_round_limit"]), ("Fix PR title", "antigravity", 2, 4))
        ev_secret = gate_events.build_gate_evaluation_event(installation_id=1001, repository_id=2002, pr_number=42, head_sha=SHA, gate_state="ready", enforcement_mode="enforce", delivery_id="deliv-sec", event_at="2026-12-29T20:55:00Z", pr_title="leak sk-" + "z" * 24)
        self.assertNotIn("pr_title", ev_secret)
        lc = gate_events.build_pr_lifecycle_event(installation_id=1001, repository_id=2002, pr_number=42, pr_state="open", event_at="2026-12-29T20:55:00Z", pr_title="Add worker heartbeat", builder_vendor="external-bot", p2_round=0, p2_round_limit=4)
        self.assertEqual((lc["pr_title"], lc["builder_vendor"], lc["p2_round"], lc["p2_round_limit"]), ("Add worker heartbeat", "external-bot", 0, 4))
        with _MockGateEventsServer() as srv:
            em = gate_events.GateEventEmitter(srv.url, GATE_HMAC_KEY)
            for bad in ({**ev, "pr_title": ""}, {**ev, "pr_title": "line1\nline2"}, {**ev, "pr_title": "x" * 201}, {**ev, "pr_title": "tok ghp_" + "a" * 30}, {**ev, "pr_title": "diff --git a/x b/x"}, {**ev, "builder_vendor": "UPPER"}, {**ev, "builder_vendor": "bad vendor"}, {**ev, "p2_round": -1}, {**ev, "p2_round": 100}, {**ev, "p2_round": True}, {**ev, "p2_round_limit": 0}, {**ev, "p2_round_limit": 100}, {**lc, "pr_title": "bad\x07title"}, {**lc, "p2_round_limit": True}):
                self.assertFalse(em.enqueue(bad), f"expected rejection for {bad!r}")
            self.assertTrue(em.enqueue(ev))
            self.assertTrue(em.enqueue(lc))
            self.assertTrue(em.flush(timeout=3.0))
            em.close()
            self.assertEqual(em.stats()["sent"], 2)
        # Reconciler end-to-end threading on gate_evaluation + pr_lifecycle (auto-merge & webhook).
        with _MockGateEventsServer() as srv:
            em, gh = gate_events.GateEventEmitter(srv.url, GATE_HMAC_KEY), _AutoMergeServer()
            gh.setup_clean_pr(pr_num=17)
            gh.prs[(REPO, 17)]["title"] = "feat:  add\tgate context"
            pol = replace(_policy(), policy_profile="solo", p2_round_limit=4)
            rec = Reconciler(_make_client(gh), webhook_secret=WEBHOOK_HMAC_KEY, repo_policies={REPO: pol}, trusted_audit_app_slugs=("code-mower-app",), gate_event_emitter=em, clock=gh.clock)
            self.assertEqual(rec.reconcile_pr(REPO, 17, source="poll").status, "published")
            raw_wh = json.dumps({"action": "opened", "installation": {"id": 789012}, "repository": {"id": 101, "full_name": REPO}, "pull_request": {"number": 18, "title": "  fix:\nstatus  ", "labels": [{"name": "builder:claude"}], "created_at": "2026-12-29T20:50:00Z", "head": {"sha": SHA}}}).encode("utf-8")
            gh.set_pr(REPO, 18, head_sha=SHA, state="open")
            rec.handle_webhook({"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "d-ctx-open", "X-Hub-Signature-256": compute_webhook_signature(raw_wh, WEBHOOK_HMAC_KEY)}, raw_wh)
            self.assertTrue(em.flush(timeout=3.0))
            rec.close()
            eval17 = next(item[3] for item in srv.received if "event_kind" not in item[3] and item[3]["pr_number"] == 17)
            self.assertEqual((eval17["pr_title"], eval17["builder_vendor"], "p2_round" in eval17, eval17["p2_round_limit"]), ("feat: add gate context", "antigravity", False, 4))
            lc17 = next(item[3] for item in srv.received if item[3].get("event_kind") == "pr_lifecycle" and item[3]["pr_number"] == 17)
            self.assertEqual((lc17["pr_title"], lc17["builder_vendor"], lc17["p2_round_limit"]), ("feat: add gate context", "antigravity", 4))
            lc18 = next(item[3] for item in srv.received if item[3].get("event_kind") == "pr_lifecycle" and item[3]["pr_number"] == 18)
            self.assertEqual((lc18["pr_title"], lc18["builder_vendor"], lc18["p2_round_limit"]), ("fix: status", "claude", 4))
            from code_mower.github_app.reconciler import _resolve_builder_vendor
            self.assertIsNone(_resolve_builder_vendor(("builder:claude", "builder:unknown-custom")))

    def test_worker_heartbeat_schema_validation_and_throttled_emission(self) -> None:
        hb = gate_events.build_worker_heartbeat_event(installation_id=191490635, worker_id="worker-host-01", cli_version="3.8.0", lane_health={"claude": "healthy", "codex": "degraded"}, active_count=1, queued_count=2, event_at="2026-12-29T20:55:00Z")
        self.assertEqual(hb, {"schema_version": "code_mower.gateEvent.v1", "event_kind": "worker_heartbeat", "idempotency_key": hb["idempotency_key"], "installation_id": 191490635, "worker_id": "worker-host-01", "cli_version": "3.8.0", "lane_health": {"claude": "healthy", "codex": "degraded"}, "active_count": 1, "queued_count": 2, "event_at": "2026-12-29T20:55:00Z"})
        self.assertTrue(hb["idempotency_key"].startswith("worker-heartbeat:191490635:worker-host-01:"))
        with _MockGateEventsServer() as srv:
            em = gate_events.GateEventEmitter(srv.url, GATE_HMAC_KEY)
            for bad in ({**hb, "installation_id": 0}, {**hb, "installation_id": True}, {**hb, "worker_id": "bad:colon"}, {**hb, "worker_id": "w" * 129}, {**hb, "cli_version": "bad version"}, {**hb, "lane_health": {"claude": "broken"}}, {**hb, "lane_health": {"BAD_UPPER": "healthy"}}, {**hb, "lane_health": {"diff": "healthy"}}, {**hb, "lane_health": {f"lane{i}": "healthy" for i in range(17)}}, {**hb, "active_count": -1}, {**hb, "active_count": 1001}, {**hb, "active_count": True}, {**hb, "queued_count": -1}, {**hb, "queued_count": 10001}, {**hb, "host": "secret-host"}, {**hb, "extra_key": "nope"}):
                self.assertFalse(em.enqueue(bad), f"expected worker_heartbeat rejection for {bad!r}")
            self.assertTrue(em.enqueue(hb))
            self.assertTrue(em.flush(timeout=3.0))
            em.close()
            self.assertEqual(em.stats()["sent"], 1)
        # Throttled periodic emission from worker_api + poll_once, skipping stale workers & missing installation_id.
        now = [1_766_900_000.0]
        with _MockGateEventsServer() as srv, GateStateStore(":memory:", clock=lambda: now[0]) as store:
            em, gh = gate_events.GateEventEmitter(srv.url, GATE_HMAC_KEY, clock=lambda: now[0]), FakeGitHubServer(profile_name="shadow")
            rec = Reconciler(GitHubAppClient(InstallationTokenProvider(replace(_make_config(profile_name="shadow", repos=(REPO,)), installation_id=191490635), transport=gh.auth_transport, signer=_dummy_signer, clock=lambda: now[0]), transport=gh.api_transport), state_store=store, gate_event_emitter=em, clock=lambda: now[0])
            store.enqueue_job(AuditDispatchKey(REPO, 5, SHA, "codex"), now=now[0])
            claim_raw = json.dumps({"worker_id": "mac-studio-1", "version": "3.8.0", "host": "build-host.internal", "lanes": ["claude", "codex"], "lane_health": {"claude": "healthy", "codex": "unavailable"}, "active_jobs": 1}).encode("utf-8")
            sig = [compute_webhook_signature(claim_raw, WEBHOOK_HMAC_KEY)]
            st, _ = worker_api.dispatch_worker_post("/worker/claim", sig, claim_raw, state_store=store, worker_token=WEBHOOK_HMAC_KEY, reconciler=rec)
            self.assertEqual(st, 200)
            # Second claim within 60s is throttled; poll_once within 60s is also throttled.
            self.assertEqual(rec.emit_worker_heartbeats(), 0)
            now[0] += 61.0
            rec.poll_once()
            # Advance past stale threshold (120s) without worker check-in -> stale worker skipped.
            now[0] += 130.0
            self.assertEqual(rec.emit_worker_heartbeats(), 0)
            self.assertTrue(em.flush(timeout=3.0))
            rec.close()
            hbs = [item[3] for item in srv.received if item[3].get("event_kind") == "worker_heartbeat"]
            self.assertEqual(len(hbs), 2)
            self.assertEqual((hbs[0]["installation_id"], hbs[0]["worker_id"], hbs[0]["cli_version"], hbs[0]["lane_health"], hbs[0]["active_count"], hbs[0]["queued_count"]), (191490635, "mac-studio-1", "3.8.0", {"claude": "healthy", "codex": "unavailable"}, 1, 1))
            # Missing host, hostname-derived, and colon worker IDs pseudonymize cleanly; missing installation_id skips.
            for raw_wid, raw_host in (("secret-laptop.local-99", "secret-laptop.local"), ("hostless-box-1", ""), ("rack:node-1", "build-host.internal")):
                store.record_worker_heartbeat(raw_wid, version="3.8.0", lanes=["codex"], host=raw_host, now=now[0])
            with _MockGateEventsServer() as srv_host:
                em_h = gate_events.GateEventEmitter(srv_host.url, GATE_HMAC_KEY, clock=lambda: now[0])
                rec_h = Reconciler(GitHubAppClient(InstallationTokenProvider(replace(_make_config(profile_name="shadow", repos=(REPO,)), installation_id=191490635), transport=gh.auth_transport, signer=_dummy_signer, clock=lambda: now[0]), transport=gh.api_transport), state_store=store, gate_event_emitter=em_h, clock=lambda: now[0])
                self.assertEqual(rec_h.emit_worker_heartbeats(), 3)
                self.assertTrue(em_h.flush(timeout=3.0))
                rec_h.close()
                for _, _, _, hb_h in srv_host.received:
                    self.assertTrue(hb_h["worker_id"].startswith("worker-"))
                    self.assertNotIn("secret-laptop", json.dumps(hb_h))
                    self.assertNotIn("hostless-box", json.dumps(hb_h))
            rec_no_iid = Reconciler(GitHubAppClient(InstallationTokenProvider(replace(_make_config(profile_name="shadow", repos=(REPO,)), installation_id=None), transport=gh.auth_transport, signer=_dummy_signer, clock=lambda: now[0]), transport=gh.api_transport), state_store=store, gate_event_emitter=gate_events.GateEventEmitter(srv.url, GATE_HMAC_KEY), clock=lambda: now[0])
            store.record_worker_heartbeat("mac-no-iid", version="3.8.0", lanes=["codex"], now=now[0])
            self.assertEqual(rec_no_iid.emit_worker_heartbeats(), 0)
            rec_no_iid.close()
            # Deterministic default_worker_id pseudonymizes stably across restarts without leaking hostname.
            from code_mower import worker as worker_mod
            from code_mower.github_app.poller import _public_worker_id
            det_a = worker_mod.default_worker_id(host="secret-box.local", install_root="/opt/cm-a")
            det_b = worker_mod.default_worker_id(host="secret-box.local", install_root="/opt/cm-b")
            pub_a1, pub_a2, pub_b = _public_worker_id(det_a, "secret-box.local"), _public_worker_id(det_a, "secret-box.local"), _public_worker_id(det_b, "secret-box.local")
            self.assertEqual(pub_a1, pub_a2)
            self.assertNotEqual(pub_a1, pub_b)
            self.assertTrue(pub_a1.startswith("worker-") and "secret-box" not in pub_a1)

    def test_installation_sync_endpoint_schema_validation_and_fifo_ordering(self) -> None:
        sec, ep, sync_ep, cloud = gate_events.GATE_S2S_SECRET_ENV, gate_events.GATE_EVENTS_ENDPOINT_ENV, gate_events.GATE_SYNC_INSTALLATION_ENDPOINT_ENV, gate_events.CLOUD_ENDPOINT_ENV
        self.assertIsNone(gate_events.resolve_gate_sync_installation_endpoint({}))
        for env, expected in (
            ({sync_ep: "https://codemower.com/api/internal/gate/sync-installation"}, "https://codemower.com/api/internal/gate/sync-installation"),
            ({sync_ep: "https://custom.example/sync", ep: "https://codemower.com/api/internal/gate/events"}, "https://custom.example/sync"),
            ({ep: "https://codemower.com/api/internal/gate/events"}, "https://codemower.com/api/internal/gate/sync-installation"),
            ({ep: "https://codemower.com/prefix/api/internal/gate/events"}, "https://codemower.com/prefix/api/internal/gate/sync-installation"),
            ({ep: "https://codemower.com/custom/events"}, "https://codemower.com/api/internal/gate/sync-installation"),
            ({cloud: "https://codemower.com/api/ingest"}, "https://codemower.com/api/internal/gate/sync-installation"),
            ({cloud: "https://codemower.com/prefix/api/ingest/"}, "https://codemower.com/prefix/api/internal/gate/sync-installation"),
            ({cloud: "https://codemower.com"}, "https://codemower.com/api/internal/gate/sync-installation"),
        ):
            self.assertEqual(gate_events.resolve_gate_sync_installation_endpoint(env), expected)
        self.assertIsNone(gate_events.GateEventEmitter.from_env({sec: GATE_HMAC_KEY, ep: "https://codemower.com/api/internal/gate/events", sync_ep: "http://codemower.com/api/internal/gate/sync-installation"}))
        em_env = gate_events.GateEventEmitter.from_env({sec: GATE_HMAC_KEY, ep: "https://codemower.com/api/internal/gate/events"})
        assert em_env is not None
        self.assertEqual(em_env.sync_installation_endpoint, "https://codemower.com/api/internal/gate/sync-installation")
        em_env.close()

        upsert = gate_events.build_installation_sync_event(
            installation_id=9001001, account_login="acme-owner", account_type="user", action="upsert_repos",
            repositories=[{"github_repository_id": 123456789, "full_name": "Acme-Owner/Widget-Home", "default_branch": "main", "enforcement_mode": "shadow", "policy_preset": "solo", "diff": "STRIP"}],
            event_at="2026-12-31T06:20:00Z", delivery_id="deliv-sync-1",
        )
        upsert_same = gate_events.build_installation_sync_event(
            installation_id=9001001, account_login="acme-owner", account_type="User", action="upsert_repos",
            repositories=[{"github_repository_id": 123456789, "full_name": "acme-owner/widget-home", "default_branch": "main", "enforcement_mode": "shadow", "policy_preset": "solo"}],
            event_at="2026-12-31T06:25:00Z", delivery_id="deliv-sync-1",
        )
        self.assertEqual(upsert["idempotency_key"], upsert_same["idempotency_key"])
        self.assertEqual(upsert, {
            "schema_version": "code_mower.gateInstallationSync.v1", "idempotency_key": upsert["idempotency_key"],
            "installation_id": 9001001, "account_login": "acme-owner", "account_type": "User", "action": "upsert_repos",
            "repositories": [{"github_repository_id": 123456789, "full_name": "acme-owner/widget-home", "default_branch": "main", "enforcement_mode": "shadow", "policy_preset": "solo"}],
            "removed_repository_ids": [], "event_at": "2026-12-31T06:20:00Z",
        })
        rem = gate_events.build_installation_sync_event(installation_id=9001001, action="remove_repos", removed_repository_ids=[20, 10, 20], event_at="2026-12-31T06:21:00Z")
        self.assertEqual((rem["action"], rem["removed_repository_ids"], "account_login" in rem), ("remove_repos", [10, 20], False))
        # Invalid entry in batch is skipped while valid entry still syncs; fallback idempotency key varies by event_at.
        partial = gate_events.build_installation_sync_event(installation_id=9001001, action="upsert_repos", repositories=[{"github_repository_id": 0, "full_name": "bad/*"}, {"github_repository_id": 55, "full_name": "acme/ok"}], event_at="2026-12-31T06:21:00Z")
        self.assertEqual([r["github_repository_id"] for r in partial["repositories"]], [55])
        st_ev = gate_events.build_installation_sync_event(installation_id=9001001, account_type="organization", action="installation_status", status="suspended", event_at="2026-12-31T06:22:00Z")
        st_ev2 = gate_events.build_installation_sync_event(installation_id=9001001, account_type="organization", action="installation_status", status="suspended", event_at="2026-12-31T06:23:00Z")
        self.assertEqual((st_ev["status"], st_ev["account_type"]), ("suspended", "Organization"))
        self.assertNotEqual(st_ev["idempotency_key"], st_ev2["idempotency_key"])

        with _MockGateEventsServer() as srv:
            em = gate_events.GateEventEmitter(srv.url, GATE_HMAC_KEY, clock=lambda: 1766800000.0)
            self.assertTrue(em.sync_installation_endpoint.endswith("/api/internal/gate/sync-installation"))
            # Cross-schema & malformed payloads rejected fail-open.
            self.assertFalse(em.enqueue(upsert))
            self.assertFalse(em.enqueue_installation_sync(gate_events.build_pr_lifecycle_event(installation_id=9001001, repository_id=123456789, pr_number=1, pr_state="open", event_at="2026-12-31T06:20:00Z")))
            for bad in (
                {**upsert, "diff": "nope"}, {**upsert, "repositories": []}, {**upsert, "extra": 1},
                {**upsert, "account_login": "../etc"}, {**upsert, "account_type": "Bot"},
                {**upsert, "repositories": [{"github_repository_id": 1, "full_name": "owner/*", "default_branch": "main"}]},
                {**upsert, "repositories": [{"github_repository_id": 1, "full_name": "a/b", "patch": "nope"}]},
                {**rem, "removed_repository_ids": []}, {**st_ev, "status": "bogus"},
                {k: v for k, v in st_ev.items() if k != "status"},
            ):
                self.assertFalse(em.enqueue_installation_sync(bad), f"expected rejection for {bad!r}")
            # FIFO ordering: sync-installation enqueued before pr_lifecycle arrives FIRST with exact path HMAC.
            self.assertTrue(em.enqueue_installation_sync(upsert))
            self.assertTrue(em.emit_pr_lifecycle(installation_id=9001001, repository_id=123456789, pr_number=4, pr_state="open", event_at="2026-12-31T06:20:01Z"))
            self.assertTrue(em.flush(timeout=3.0))
            em.close()
            self.assertEqual([item[0] for item in srv.received], ["/api/internal/gate/sync-installation", "/api/internal/gate/events"])
            for path, hdrs, raw, _body in srv.received:
                self.assertEqual(hdrs["x-codemower-signature-256"], gate_events.compute_gate_request_signature(GATE_HMAC_KEY, 1766800000, "POST", path, raw))


if __name__ == "__main__":
    unittest.main()
