"""Offline unit and loopback HTTP tests for POST /tasks/evaluate-replay."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import http.client
import json
import threading
import unittest
from unittest.mock import patch
from typing import Any

from code_mower.managed_reviewer import (
    HttpResponse, MAX_GITHUB_COMPARE_FILES, ManagedReviewResult,
    collect_api_compare_diff, sign_evidence_envelope, verify_evidence_envelope,
)
from code_mower.managed_reviewer.server import (
    HEADER_SIGNATURE, HEADER_TIMESTAMP, ManagedReviewerConfig,
    create_server, mint_scoped_replay_read_token, sign_s2s_request,
)

BASE_SHA, HEAD_SHA, FIXED_NOW = "b" * 40, "a" * 40, 1_700_000_000
REPLAY_RUN_ID = "123e4567-e89b-42d3-a456-426614174000"
S2S_KEY, EVIDENCE_KEY = "s2s-replay-key", "ev-replay-key"
OK_URL = f"https://api.github.com/repos/owner/repo/compare/{BASE_SHA}...{HEAD_SHA}"
BASE_OK: dict[str, Any] = {"status": "ahead", "url": OK_URL, "base_commit": {"sha": BASE_SHA}, "commits": [{"sha": HEAD_SHA}], "total_commits": 1}


def _json_resp(payload: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(status, json.dumps(payload).encode("utf-8"))


def _replay_payload(**overrides: Any) -> dict[str, Any]:
    return {"tenant_id": "tenant-1", "replay_run_id": REPLAY_RUN_ID, "installation_id": 101, "repository_id": 202, "repo_full_name": "owner/repo", "pr_number": 42, "base_sha": BASE_SHA, "head_sha": HEAD_SHA, "evaluation_kind": "historical_replay", "builder_vendors": ["antigravity"], **overrides}


def _cfg(**overrides: Any) -> ManagedReviewerConfig:
    return ManagedReviewerConfig(**{"host": "127.0.0.1", "enabled": True, "repo_allowlist": frozenset({"owner/repo"}), "s2s_secret": S2S_KEY, "evidence_secret": EVIDENCE_KEY, "openai_api_key": "oa-replay-val", "anthropic_api_key": "an-replay-val", **overrides})


class ManagedReviewerReplayTests(unittest.TestCase):
    @contextmanager
    def _running_server(self, config: ManagedReviewerConfig, **kwargs: Any) -> Iterator[int]:
        srv = create_server(config, bind_port=0, **{**{"clock": lambda: FIXED_NOW}, **kwargs})
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            yield srv.server_address[1]
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def _req(self, port: int, method: str, path: str, payload: Any = None, *, sign: bool = True, ts: int = FIXED_NOW) -> tuple[int, dict[str, str], dict[str, Any]]:
        raw = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", **({HEADER_TIMESTAMP: str(ts), HEADER_SIGNATURE: sign_s2s_request(S2S_KEY, ts, raw)} if sign else {})} if raw is not None else {}
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=raw, headers=headers)
            r = conn.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, json.loads(r.read().decode("utf-8"))
        finally:
            conn.close()

    def test_happy_path_immutable_compare_redaction_and_zero_github_writes(self) -> None:
        raw_marker, secret_tok, gh_calls, llm_calls, prompts = "UNIQUE_REPLAY_RAW_7712", "ghp_" + "Z" * 36, [], [], []
        files = [
            {"filename": "package-lock.json", "status": "modified", "patch": None},
            {"filename": ".env.local", "status": "added", "patch": None},
            {"filename": "src/service.py", "status": "modified", "patch": f"@@ -1 +1 @@\n-old = 1\n+{raw_marker} = '{secret_tok}'", "additions": 1, "deletions": 1, "changes": 2, "contents_url": f"https://api.github.com/repos/owner/repo/contents/src/service.py?ref={HEAD_SHA}"},
        ]
        gh_transport = lambda m, u, _h, b, _t: (gh_calls.append((m, u, b)), _json_resp({**BASE_OK, "files": files}))[1]  # noqa: E731

        def llm_transport(_m: str, url: str, _h: Any, body: bytes | None, _t: float) -> HttpResponse:
            llm_calls.append(url)
            prompts.append((body or b"").decode("utf-8"))
            if "openai.com" in url:
                return _json_resp({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"verdict": "PASS", "findings": []})}}]})
            return _json_resp({"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps({"verdict": "BLOCKED", "findings": [{"severity": "P2", "category": "correctness", "file_path": "src/service.py", "line_start": 1, "line_end": 1}]})}]})

        with self._running_server(_cfg(), replay_token_provider=lambda _i, _r, _n: "ghs-ro-tok", github_transport=gh_transport, llm_transport=llm_transport) as port:
            status, _, body = self._req(port, "POST", "/tasks/evaluate-replay", _replay_payload())
            self.assertEqual((status, body["ok"], body["status"], body["replay_run_id"], body["base_sha"], body["head_sha"]), (200, True, "ok", REPLAY_RUN_ID, BASE_SHA, HEAD_SHA))
            self.assertEqual([(m, u == OK_URL, b is None) for m, u, b in gh_calls], [("GET", True, True)])
            self.assertEqual([(e["payload"]["lane"], e["payload"]["evaluation_kind"], e["payload"]["verdict"]) for e in body["envelopes"]], [("openai", "historical_replay", "PASS"), ("anthropic", "historical_replay", "BLOCKED")])
            self.assertTrue(all(secret_tok not in p and "[REDACTED]" in p for p in prompts))
            self.assertFalse(any(s in json.dumps(body) for s in (raw_marker, secret_tok, "oa-replay-val", "an-replay-val", "ghs-ro-tok", S2S_KEY, EVIDENCE_KEY)))
            for env in body["envelopes"]:
                self.assertEqual(verify_evidence_envelope(env, EVIDENCE_KEY, now=FIXED_NOW + 10, expected_bindings={"tenant_id": "tenant-1", "repository_id": 202, "pr_number": 42, "replay_run_id": REPLAY_RUN_ID, "base_sha": BASE_SHA, "head_sha": HEAD_SHA, "evaluation_kind": "historical_replay"}), (True, None))
                self.assertEqual(verify_evidence_envelope(env, EVIDENCE_KEY, now=FIXED_NOW + 10, expected_bindings={"replay_run_id": "00000000-0000-4000-8000-000000000000"}), (False, "binding_mismatch:replay_run_id"))
            llm_calls.clear()
            st2, _, b2 = self._req(port, "POST", "/tasks/evaluate-replay", _replay_payload(builder_vendors=["builder:claude"]), ts=FIXED_NOW + 1)
            self.assertEqual((st2, [e["payload"]["lane"] for e in b2["envelopes"]], len(llm_calls), "openai.com" in llm_calls[0]), (200, ["openai"], 1, True))

    def test_validation_method_allowlist_kill_switch_auth_and_token_scope(self) -> None:
        with self._running_server(_cfg(enabled=False), replay_token_provider=lambda _i, _r, _n: "ghs-ro-tok") as port:
            st_get, hdrs, body_get = self._req(port, "GET", "/tasks/evaluate-replay")
            self.assertEqual((st_get, hdrs.get("allow"), body_get), (405, "POST", {"ok": False, "error": "method_not_allowed"}))
            self.assertEqual(self._req(port, "POST", "/tasks/evaluate-replay", _replay_payload(), sign=False)[0], 401)
            self.assertEqual(self._req(port, "POST", "/tasks/evaluate-replay", _replay_payload())[0], 503)

        with self._running_server(_cfg(), token_provider=lambda _i, _r, _n: "ghs-live-pr-tok") as port:
            self.assertEqual(self._req(port, "POST", "/tasks/evaluate-replay", _replay_payload())[0::2], (503, {"ok": False, "error": "github_app_unconfigured"}))

        with self._running_server(_cfg(), replay_token_provider=lambda _i, _r, _n: "ghs-ro-tok") as port:
            for idx, bad in enumerate((
                _replay_payload(evaluation_kind="live_enforced"), _replay_payload(evaluation_kind="live_shadow"),
                _replay_payload(replay_run_id="not-a-uuid"), _replay_payload(base_sha="abc1234"), _replay_payload(head_sha="abc1234"),
                {k: v for k, v in _replay_payload().items() if k != "base_sha"}, {**_replay_payload(), "github_token": "smuggled"},
            )):
                self.assertEqual(self._req(port, "POST", "/tasks/evaluate-replay", bad, ts=FIXED_NOW - idx)[0], 400)
            self.assertEqual(self._req(port, "POST", "/tasks/review", {k: v for k, v in _replay_payload().items() if k not in {"replay_run_id", "base_sha"}}, ts=FIXED_NOW - 10)[0], 400)
            self.assertEqual(self._req(port, "POST", "/tasks/evaluate-replay", _replay_payload(repo_full_name="owner/unlisted"))[0], 403)
            blocked = _replay_payload(builder_vendors=["claude", "codex"])
            st_b, _, body_b = self._req(port, "POST", "/tasks/evaluate-replay", blocked)
            self.assertEqual((st_b, body_b["status"], body_b["reason"], body_b["replay_run_id"], body_b["envelopes"]), (200, "blocked", "no_eligible_vendor_lane", REPLAY_RUN_ID, []))
            self.assertEqual(self._req(port, "POST", "/tasks/evaluate-replay", blocked)[0], 401)

        with patch("code_mower.managed_reviewer.server.mint_app_jwt", return_value="jwt.hdr.sig"):
            future_exp, mint_kw = "2099-01-01T00:00:00Z", {"app_id": "123", "private_key_pem": "pem", "installation_id": 101, "repository_id": 202, "repo_full_name": "owner/repo", "clock": lambda: FIXED_NOW}
            def ok_mint(method: str, url: str, _h: Any, body: bytes | None, _t: float) -> HttpResponse:
                self.assertEqual((method, url.endswith("/app/installations/101/access_tokens"), json.loads((body or b"{}").decode("utf-8"))), ("POST", True, {"repository_ids": [202], "permissions": {"contents": "read"}}))
                return _json_resp({"token": "ghs_ro_replay", "expires_at": future_exp, "permissions": {"contents": "read", "metadata": "read"}, "repository_selection": "selected", "repositories": [{"id": 202, "full_name": "owner/repo"}]}, 201)
            self.assertEqual(mint_scoped_replay_read_token(transport=ok_mint, **mint_kw), "ghs_ro_replay")
            for forbidden in ({"contents": "read", "checks": "write"}, {"contents": "read", "statuses": "write"}, {"contents": "read", "pull_requests": "write"}, {"contents": "write"}):
                with self.assertRaises(RuntimeError):
                    mint_scoped_replay_read_token(transport=lambda *_a, p=forbidden: _json_resp({"token": "ghs_bad", "expires_at": future_exp, "permissions": p, "repository_selection": "selected", "repositories": [{"id": 202, "full_name": "owner/repo"}]}, 201), **mint_kw)

    def test_fail_closed_incomplete_with_zero_llm_calls(self) -> None:
        llm_calls: list[str] = []
        one_add = {"additions": 1, "deletions": 0, "changes": 1}
        f_added = {"filename": "src/a.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+x", **one_add}
        cases: tuple[tuple[str, HttpResponse], ...] = (
            ("sha_unavailable", _json_resp({"message": "Not Found"}, 404)),
            ("sha_unavailable", _json_resp({"message": "No common ancestor"}, 422)),
            ("diff_too_large", _json_resp({"message": "Diff too large"}, 406)),
            ("diff_truncated", _json_resp(BASE_OK)),
            ("diff_truncated", _json_resp({**BASE_OK, "total_commits": 251, "files": [f_added]})),
            ("diff_unavailable", _json_resp({**BASE_OK, "status": ["ahead"], "files": []})),
            ("diff_unavailable", _json_resp({**BASE_OK, "status": "identical", "commits": [], "total_commits": 0, "files": [f_added]})),
            ("diff_unavailable", _json_resp({**BASE_OK, "truncated": "true", "files": []})),
            ("diff_unavailable", _json_resp({"status": "ahead", "url": OK_URL, "base_commit": {"sha": BASE_SHA}, "files": [f_added]})),
            ("diff_unavailable", _json_resp({**BASE_OK, "commits": [{"sha": "c" * 40}], "files": [f_added]})),
            ("omitted_patch", _json_resp({**BASE_OK, "files": [{"filename": "src/big.py", "status": "modified", "additions": 10, "deletions": 0, "changes": 10}]})),
            ("omitted_patch", _json_resp({**BASE_OK, "files": [{"filename": "src/bin.dat", "status": "added", "additions": 0, "deletions": 0, "changes": 0}]})),
            ("omitted_patch", _json_resp({**BASE_OK, "files": [{"filename": "src/h.py", "status": "modified", "patch": "@@ -1,3 +1,3 @@\n-old\n+new", "additions": 1, "deletions": 1, "changes": 2}]})),
            ("omitted_patch", _json_resp({**BASE_OK, "files": [{"filename": "src/dup.py", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b\n@@ -1 +1 @@\n-a\n+b", "additions": 2, "deletions": 2, "changes": 4}]})),
            ("omitted_patch", _json_resp({**BASE_OK, "files": [{"filename": "src/gap.py", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b\n@@ -10 +15 @@\n-c\n+d", "additions": 2, "deletions": 2, "changes": 4}]})),
            ("no_reviewable_files", _json_resp({**BASE_OK, "files": [{"filename": "package-lock.json", "status": "modified", "patch": "@@ -0,0 +1 @@\n+x", **one_add}]})),
            ("too_many_files", _json_resp({**BASE_OK, "files": [{**f_added, "filename": f"src/f{i}.py"} for i in range(MAX_GITHUB_COMPARE_FILES)]})),
        )
        for idx, (expected_reason, gh_resp) in enumerate(cases):
            with self.subTest(reason=expected_reason, idx=idx):
                llm_calls.clear()
                with self._running_server(_cfg(), replay_token_provider=lambda _i, _r, _n: "ghs-ro-tok", github_transport=lambda *_a, r=gh_resp: r, llm_transport=lambda _m, u, *_a: (llm_calls.append(u), _json_resp({}))[1]) as port:
                    status, _, body = self._req(port, "POST", "/tasks/evaluate-replay", _replay_payload())
                    self.assertEqual((status, body["ok"], body["status"], body["reason"], body["replay_run_id"], body["envelopes"]), (200, True, "incomplete", expected_reason, REPLAY_RUN_ID, []))
                    self.assertEqual(llm_calls, [])

        collect = lambda fs, **kw: collect_api_compare_diff(owner="owner", repo="repo", pr_number=42, base_sha=BASE_SHA, head_sha=HEAD_SHA, transport=lambda *_: _json_resp({**BASE_OK, "files": fs}), **kw)  # noqa: E731
        res_ff = collect([{"filename": "src/ff.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+x = '\x0c'\n", **one_add}])
        self.assertEqual((res_ff.status, res_ff.base_sha), ("complete", BASE_SHA))
        for bad_kw in ({"base_sha": "f" * 40, "collected_diff": res_ff}, {"head_sha": "a" * 7, "result": ManagedReviewResult("openai", "ok", "PASS", (), None, "a" * 7, res_ff.diff_identity)}):
            with self.assertRaises(ValueError):
                sign_evidence_envelope(**{"tenant_id": "t", "installation_id": 1, "repository_id": 2, "pr_number": 42, "head_sha": HEAD_SHA, "diff_identity": res_ff.diff_identity or "", "lane": "openai", "evaluation_kind": "historical_replay", "provenance_status": "verified", "result": ManagedReviewResult("openai", "ok", "PASS", (), None, HEAD_SHA, res_ff.diff_identity), "secret": EVIDENCE_KEY, "now": FIXED_NOW, "replay_run_id": REPLAY_RUN_ID, "base_sha": BASE_SHA, **bad_kw})
        self.assertEqual((collect([{**f_added, "patch": "@@ -0,0 +1 @@\n+" + "x" * 40}], max_diff_bytes=20).reason, collect([f_added, {**f_added, "filename": "src/b.py"}], max_files=1).reason, collect([{"filename": "src/b.py", "previous_filename": "src/" + "p" * 80 + ".py", "status": "renamed", "patch": None, "additions": 0, "deletions": 0, "changes": 0}], max_input_tokens=15).reason), ("diff_too_large", "too_many_files", "token_cap_exceeded"))


if __name__ == "__main__":
    unittest.main()
