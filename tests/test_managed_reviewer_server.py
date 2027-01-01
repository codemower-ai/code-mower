"""Offline unit and loopback HTTP tests for the managed reviewer Cloud Run service."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import http.client
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
from typing import Any

from code_mower.managed_reviewer import HttpResponse, verify_evidence_envelope
from code_mower.managed_reviewer.__main__ import main as cli_main, run_healthcheck
from code_mower.managed_reviewer.server import (
    HEADER_SIGNATURE, HEADER_TIMESTAMP, MAX_REQUEST_BYTES, ManagedReviewerConfig,
    create_server, mint_scoped_pr_read_token, sign_s2s_request,
)

HEAD_SHA, BASE_SHA, FIXED_NOW = "a" * 40, "b" * 40, 1_700_000_000
S2S_KEY, EVIDENCE_KEY = "s2s-test-key", "ev-test-key"
DOCKERFILE_PATH = Path(__file__).resolve().parents[1] / "docker" / "managed-reviewer.Dockerfile"


def _json_resp(payload: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(status, json.dumps(payload).encode("utf-8"))


def _review_payload(**overrides: Any) -> dict[str, Any]:
    return {"tenant_id": "tenant-1", "installation_id": 101, "repository_id": 202, "repo_full_name": "owner/repo", "pr_number": 42, "head_sha": HEAD_SHA, "evaluation_kind": "live_enforced", "builder_vendors": ["antigravity"], **overrides}


def _cfg(**overrides: Any) -> ManagedReviewerConfig:
    return ManagedReviewerConfig(**{"host": "127.0.0.1", "enabled": True, "repo_allowlist": frozenset({"owner/repo"}), "s2s_secret": S2S_KEY, "evidence_secret": EVIDENCE_KEY, "openai_api_key": "oa-secret-val", "anthropic_api_key": "an-secret-val", **overrides})


def _gh_transport(files: list[dict[str, Any]]) -> Any:
    return lambda _m, url, _h, _b, _t: _json_resp({"head": {"sha": HEAD_SHA}, "base": {"sha": BASE_SHA, "repo": {"id": 202, "full_name": "owner/repo"}}, "changed_files": len(files)}) if "/files" not in url else _json_resp(files)


class ManagedReviewerServerTests(unittest.TestCase):
    @contextmanager
    def _running_server(self, config: ManagedReviewerConfig, **kwargs: Any) -> Iterator[int]:
        srv = create_server(config, bind_port=0, **{**{"clock": lambda: FIXED_NOW}, **kwargs})
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield srv.server_address[1]
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)

    def _http(self, port: int, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            return (r := conn.getresponse()).status, json.loads(r.read().decode("utf-8"))
        finally:
            conn.close()

    def _post_review(self, port: int, payload: Any, *, sign: bool = True, ts: int | str = FIXED_NOW, sig_override: str | None = None) -> tuple[int, dict[str, Any]]:
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if sign:
            headers[HEADER_TIMESTAMP] = str(ts)
            headers[HEADER_SIGNATURE] = sig_override or sign_s2s_request(S2S_KEY, int(ts) if str(ts).isdigit() and len(str(ts)) <= 18 else FIXED_NOW, raw)
        return self._http(port, "POST", "/tasks/review", raw, headers)

    def test_health_auth_replay_bounds_kill_switch_readyz_and_allowlist(self) -> None:
        with self._running_server(_cfg(enabled=False), token_provider=lambda _i, _r, _n: "ghs-tok") as port:
            self.assertEqual(self._http(port, "GET", "/livez"), (200, {"ok": True, "service": "managed-reviewer"}))
            with patch.dict("os.environ", {"CODE_MOWER_MANAGED_REVIEWER_HOST": "0.0.0.0", "PORT": str(port)}):
                self.assertTrue(run_healthcheck(host="127.0.0.1", port=port, endpoint="/livez") and cli_main(["healthcheck", "--endpoint", "/livez"]) == 0)
            status, ready = self._http(port, "GET", "/readyz")
            self.assertEqual((status, ready), (200, {"ok": True, "enabled": False, "providers": ["openai", "anthropic"], "allowlist_count": 1}))
            self.assertFalse(any(s in json.dumps(ready) for s in ("owner/repo", "oa-secret-val")))
            for method, path, code in (("GET", "/tasks/review", 405), ("GET", "/unknown", 404), ("PUT", "/tasks/review", 501)):
                self.assertEqual(self._http(port, method, path)[0], code)
            for kw in ({"sign": False}, {"sig_override": "sha256=" + "0" * 64}, {"ts": FIXED_NOW - 61}, {"ts": FIXED_NOW + 6}, {"ts": "9" * 5000}):
                self.assertEqual(self._post_review(port, _review_payload(), **kw)[0], 401)
            self.assertEqual(self._post_review(port, b"x" * (MAX_REQUEST_BYTES + 1))[0], 413)
            self.assertEqual(self._post_review(port, _review_payload()), (503, {"ok": False, "error": "managed_reviewer_disabled"}))

        with self._running_server(_cfg(anthropic_api_key=""), token_provider=lambda _i, _r, _n: "ghs-tok") as port:
            self.assertEqual(self._http(port, "GET", "/readyz")[0], 200)
            self.assertEqual(self._post_review(port, _review_payload(repo_full_name="owner/other-repo")), (403, {"ok": False, "error": "repository_not_allowlisted"}))
            self.assertEqual(self._post_review(port, {**_review_payload(), "github_token": "smuggled"})[0], 400)
            blocked = _review_payload(builder_vendors=["claude", "codex"])
            self.assertEqual(self._post_review(port, blocked), (200, {"ok": False, "status": "blocked", "reason": "no_eligible_vendor_lane", "envelopes": []}))
            self.assertEqual(self._post_review(port, blocked), (401, {"ok": False, "error": "replay_detected"}))

        with self._running_server(_cfg(s2s_secret="", evidence_secret="")) as port:
            self.assertEqual(self._http(port, "GET", "/readyz")[0], 503)
            self.assertEqual(self._post_review(port, _review_payload(), sign=False), (503, {"ok": False, "error": "s2s_secret_unconfigured"}))

    def test_dual_vendor_post_review_timestamp_liveness_repo_id_and_fail_closed(self) -> None:
        raw_marker, llm_calls, now_box = "UNIQUE_RAW_DIFF_MARKER_4421", [], [FIXED_NOW]
        in_llm, release_llm = threading.Event(), threading.Event()
        gh_ok = _gh_transport([{"filename": "src/app.py", "status": "modified", "patch": f"@@ -0,0 +1 @@\n+{raw_marker}", "additions": 1, "deletions": 0, "changes": 1}])

        def llm_transport(_m: str, url: str, _h: Any, _b: Any, _t: float) -> HttpResponse:
            llm_calls.append(url)
            if not release_llm.is_set():
                in_llm.set()
                release_llm.wait(timeout=3)
            now_box[0] += 25
            return _json_resp({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"verdict": "PASS", "findings": []})}}]}) if "openai.com" in url else _json_resp({"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps({"verdict": "BLOCKED", "findings": [{"severity": "P2", "category": "correctness", "file_path": "src/app.py", "line_start": 1, "line_end": 1}]})}]})

        with self._running_server(_cfg(), token_provider=lambda _i, _r, _n: "ghs-ephemeral", github_transport=gh_ok, llm_transport=llm_transport, clock=lambda: now_box[0]) as port:
            box: list[tuple[int, dict[str, Any]]] = []
            t = threading.Thread(target=lambda: box.append(self._post_review(port, _review_payload(), ts=now_box[0])))
            t.start()
            self.assertTrue(in_llm.wait(timeout=3))
            self.assertEqual(self._http(port, "GET", "/livez"), (200, {"ok": True, "service": "managed-reviewer"}))
            self.assertEqual(self._post_review(port, _review_payload(builder_vendors=["builder:claude"]), ts=FIXED_NOW), (503, {"ok": False, "error": "busy"}))
            release_llm.set()
            t.join(timeout=5)
            status, body = box[0]
            self.assertEqual((status, body["ok"], body["status"], [(e["payload"]["lane"], e["payload"]["verdict"], len(e["payload"]["findings"])) for e in body["envelopes"]]), (200, True, "ok", [("openai", "PASS", 0), ("anthropic", "BLOCKED", 1)]))
            self.assertFalse(any(s in json.dumps(body) for s in (raw_marker, "oa-secret-val", "an-secret-val", "ghs-ephemeral", S2S_KEY, EVIDENCE_KEY)))
            for env in body["envelopes"]:
                self.assertEqual(verify_evidence_envelope(env, EVIDENCE_KEY, now=now_box[0] + 20, expected_bindings={"tenant_id": "tenant-1", "repository_id": 202, "pr_number": 42, "head_sha": HEAD_SHA}), (True, None))
            llm_calls.clear()
            status, claude_body = self._post_review(port, _review_payload(builder_vendors=["builder:claude"]), ts=FIXED_NOW)
            self.assertEqual((status, [e["payload"]["lane"] for e in claude_body["envelopes"]], len(llm_calls), "openai.com" in llm_calls[0]), (200, ["openai"], 1, True))
            llm_calls.clear()
            self.assertEqual(self._post_review(port, _review_payload(repository_id=999), ts=now_box[0]), (200, {"ok": True, "status": "incomplete", "reason": "repository_binding_mismatch", "envelopes": []}))
            self.assertEqual(llm_calls, [])

        for files, reason in (([{"filename": "src/big.py", "status": "modified", "additions": 10, "deletions": 0, "changes": 10}], "omitted_patch"), ([{"filename": "package-lock.json", "status": "modified", "patch": "@@ -1 +1 @@\n+x", "additions": 1, "deletions": 0, "changes": 1}], "no_reviewable_files")):
            llm_calls.clear()
            with self._running_server(_cfg(), token_provider=lambda _i, _r, _n: "ghs-ephemeral", github_transport=_gh_transport(files), llm_transport=llm_transport) as port:
                self.assertEqual(self._post_review(port, _review_payload()), (200, {"ok": True, "status": "incomplete", "reason": reason, "envelopes": []}))
                self.assertEqual(llm_calls, [])

    def test_env_defaults_token_mint_expiry_scope_and_dockerfile(self) -> None:
        cfg = ManagedReviewerConfig.from_env({})
        self.assertEqual((cfg.port, cfg.enabled, cfg.available_providers, cfg.repo_allowlist), (8080, False, (), frozenset()))
        for bad_env in ({"PORT": "0"}, {"CODE_MOWER_MANAGED_REVIEWER_REPO_ALLOWLIST": "not-a-slug"}):
            with self.assertRaises(ValueError):
                ManagedReviewerConfig.from_env(bad_env)
        with patch("code_mower.managed_reviewer.server.mint_app_jwt", return_value="jwt.header.sig"):
            future_exp, past_exp = "2099-01-01T00:00:00Z", "2020-01-01T00:00:00Z"
            def ok_transport(method: str, url: str, _h: Any, body: bytes | None, _t: float) -> HttpResponse:
                self.assertEqual((method, url.endswith("/app/installations/101/access_tokens"), json.loads((body or b"{}").decode("utf-8"))), ("POST", True, {"repository_ids": [202], "permissions": {"pull_requests": "read"}}))
                return _json_resp({"token": "ghs_scoped", "expires_at": future_exp, "permissions": {"pull_requests": "read", "metadata": "read"}, "repository_selection": "selected", "repositories": [{"id": 202, "full_name": "owner/repo"}]}, 201)
            self.assertEqual(mint_scoped_pr_read_token(app_id="123", private_key_pem="pem", installation_id=101, repository_id=202, repo_full_name="owner/repo", transport=ok_transport, clock=lambda: FIXED_NOW), "ghs_scoped")
            for bad_resp in ({"token": "ghs_wide", "expires_at": future_exp, "permissions": {"contents": "write", "pull_requests": "read"}, "repository_selection": "selected", "repositories": [{"id": 202, "full_name": "owner/repo"}]}, {"token": "ghs_old", "expires_at": past_exp, "permissions": {"pull_requests": "read"}, "repository_selection": "selected", "repositories": [{"id": 202, "full_name": "owner/repo"}]}):
                with self.assertRaises(RuntimeError):
                    mint_scoped_pr_read_token(app_id="123", private_key_pem="pem", installation_id=101, repository_id=202, repo_full_name="owner/repo", transport=lambda *_a, br=bad_resp: _json_resp(br, 201), clock=lambda: FIXED_NOW)
        dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")
        self.assertTrue(all(x in dockerfile for x in ("USER 10001:10001", "PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1", 'ENTRYPOINT ["python", "-m", "code_mower.managed_reviewer"]', "healthcheck")))


if __name__ == "__main__":
    unittest.main()
