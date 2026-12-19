"""Tests for bounded transient-infra retry helper and CLI audit runner wiring."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from code_mower import antigravity_cli_audit_pr, audit_retry, claude_audit_pr, codex_audit_pr, gemini_cli_audit_pr, package_manifest


def _claude_pass_stdout() -> str:
    return json.dumps({"structured_output": {"schema": claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "verdict": "pass", "summary": "Clean review.", "findings": []}})


class AuditRetryTests(unittest.TestCase):
    def test_resolve_infra_retry_limit_defaults_clamping_and_validation(self) -> None:
        for env, expected in (({}, 1), ({"CODE_MOWER_AUDIT_INFRA_RETRIES": "  "}, 1), ({"CODE_MOWER_AUDIT_INFRA_RETRIES": "0"}, 0), ({"CODE_MOWER_AUDIT_INFRA_RETRIES": "1"}, 1), ({"CODE_MOWER_AUDIT_INFRA_RETRIES": "2"}, 2), ({"CODE_MOWER_AUDIT_INFRA_RETRIES": "5"}, 2)):
            self.assertEqual(audit_retry.resolve_infra_retry_limit(env), expected)
        for bad in ("-1", "abc", "1.5", "true", "1_0", "+1", "\u0661"):
            with self.assertRaises(ValueError):
                audit_retry.resolve_infra_retry_limit({"CODE_MOWER_AUDIT_INFRA_RETRIES": bad})
        for bad_default in (-1, 3, True):
            with self.assertRaises(ValueError):
                audit_retry.resolve_infra_retry_limit({}, default=bad_default)  # type: ignore[arg-type]

    def test_transient_classification_retryable_and_non_retryable(self) -> None:
        retryable_cases = [
            (dict(exc=subprocess.TimeoutExpired(["claude"], 60)), "subprocess_timeout"),
            (dict(exc=TimeoutError("read timed out")), "timeout_error"),
            (dict(exc=ConnectionResetError("reset")), "connection_error"),
            (dict(exc=urllib.error.URLError("temporary dns failure")), "url_error"),
            (dict(exc=urllib.error.HTTPError("https://api.example/x", 503, "Unavailable", {}, None)), "http_503"),
            (dict(exc=urllib.error.HTTPError("https://api.example/x", 429, "Rate limit", {}, None)), "http_429"),
            (dict(returncode=-9), "signal_9"),
            (dict(returncode=124), "exit_124_timeout"),
            (dict(returncode=137), "exit_137_sigkill"),
            (dict(returncode=143), "exit_143_sigterm"),
            (dict(returncode=1, stderr="HTTP 502 Bad Gateway"), "http_502"),
            (dict(returncode=1, stderr="503 Service Unavailable"), "http_503"),
            (dict(returncode=1, stderr="504 Gateway Timeout"), "http_504"),
            (dict(returncode=1, stderr="rate limit exceeded"), "rate_limit"),
            (dict(returncode=1, stderr="API overloaded"), "overloaded"),
            (dict(returncode=1, stderr="temporarily unavailable"), "temporarily_unavailable"),
            (dict(returncode=1, stderr="ECONNRESET from peer"), "connection_reset"),
            (dict(returncode=1, stderr="ETIMEDOUT contacting host"), "timeout"),
            (dict(returncode=1, summary="request timed out"), "timeout"),
            (dict(returncode=1, http_status=408), "http_408"),
            (dict(returncode=1, http_status=500), "http_500"),
            (dict(returncode=1, stderr="HTTP status 503"), "http_503"),
            (dict(returncode=1, stderr="http_status=502 api_error_status=502"), "http_502"),
            (dict(returncode=1, stderr="HTTP/2 500"), "http_500"),
            (dict(returncode=1, stderr="line 401 failed; HTTP 503 Service Unavailable"), "http_503"),
            (dict(exc=subprocess.TimeoutExpired(["codex"], 60, output="401 unauthorized budget_exhausted")), "subprocess_timeout"),
            (dict(exc=subprocess.CalledProcessError(137, ["codex"], output="401 unauthorized budget_exhausted", stderr="")), "exit_137_sigkill"),
            (dict(exc=subprocess.CalledProcessError(1, ["codex"], stderr="connection reset by peer")), "connection_reset"),
        ]
        for kwargs, expected in retryable_cases:
            with self.subTest(expected=expected):
                self.assertEqual(audit_retry.is_transient_infra_failure(**kwargs), (True, expected))

        non_retryable_cases = [
            (dict(exc=FileNotFoundError("missing")), "non_retryable_exception"),
            (dict(exc=ValueError("bad config")), "non_retryable_exception"),
            (dict(exc=urllib.error.HTTPError("https://api.example/x", 401, "Unauthorized", {}, None)), "auth_error"),
            (dict(exc=urllib.error.HTTPError("https://api.example/x", 403, "Forbidden", {}, None)), "auth_error"),
            (dict(exc=urllib.error.HTTPError("https://api.example/x", 404, "Not Found", {}, None)), "http_client_error"),
            (dict(returncode=2, stderr="error: unrecognized option --timeout"), "cli_usage_error"),
            (dict(returncode=2, stderr="usage: cli [--timeout N]\ninvalid argument: timeout must be int"), "cli_usage_error"),
            (dict(returncode=2, stderr="boom"), "non_transient_exit"),
            (dict(returncode=1, stderr="code=503 status: 429 response=502 at src/app.py:503"), "non_transient_exit"),
            (dict(returncode=1, http_status=401), "auth_error"),
            (dict(exc=subprocess.TimeoutExpired(["claude"], 60, stderr=b"401 Unauthorized: login required")), "auth_error"),
            (dict(exc=subprocess.TimeoutExpired(["claude"], 60, stderr="budget_exhausted")), "budget_exhausted"),
            (dict(returncode=1, stderr="401 Unauthorized after timeout"), "auth_error"),
            (dict(returncode=137, stderr="token expired"), "auth_error"),
            (dict(returncode=1, stderr="invalid_api_key: authentication failed"), "auth_error"),
            (dict(returncode=1, stderr="login required"), "auth_error"),
            (dict(returncode=1, stderr="budget_exhausted max_budget_usd reached"), "budget_exhausted"),
            (dict(exc=subprocess.TimeoutExpired(["claude"], 60), summary="budget_exhausted"), "budget_exhausted"),
            (dict(returncode=1, summary="PR head changed during audit"), "stale_head"),
            (dict(returncode=0, summary="PASS"), "terminal_verdict"),
            (dict(returncode=0, summary="BLOCKED"), "terminal_verdict"),
            (dict(returncode=0, summary="STALE"), "terminal_verdict"),
        ]
        for kwargs, expected in non_retryable_cases:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(audit_retry.is_transient_infra_failure(**kwargs), (False, expected))

    def test_run_with_infra_retry_budget_backoff_and_sanitization(self) -> None:
        calls, sleeps = 0, []

        def flaky() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise subprocess.CalledProcessError(1, ["cli"], stderr="HTTP 503 credential=example-secret")
            return "ok"

        res, meta = audit_retry.run_with_infra_retry(flaky, max_retries=1, backoff_seconds=2.5, sleep_fn=sleeps.append)
        self.assertEqual((res, sleeps, meta), ("ok", [2.5], {"attempts": 2, "infra_retry_attempted": True, "infra_retry_reason": "http_503"}))
        calls, sleeps = 0, []

        def always_timeout() -> str:
            nonlocal calls
            calls += 1
            raise subprocess.TimeoutExpired(["cli"], 30)

        for retries, backoff, exp_calls, exp_sleeps in ((0, 5.0, 1, []), (1, 1.0, 2, [1.0])):
            calls, sleeps = 0, []
            with self.assertRaises(subprocess.TimeoutExpired):
                audit_retry.run_with_infra_retry(always_timeout, max_retries=retries, backoff_seconds=backoff, sleep_fn=sleeps.append)
            self.assertEqual((calls, sleeps), (exp_calls, exp_sleeps))
        outcomes = iter(["transient", "done"])
        res, meta = audit_retry.run_with_infra_retry(lambda: next(outcomes), max_retries=1, backoff_seconds=0.0, is_retryable_result=lambda v: (v == "transient", "raw secret stderr with spaces!"))
        self.assertEqual((res, meta), ("done", {"attempts": 2, "infra_retry_attempted": True, "infra_retry_reason": "transient_infra_failure"}))
        for bad_kw in ({"max_retries": -1}, {"max_retries": True}, {"backoff_seconds": -0.1}, {"backoff_seconds": float("nan")}, {"backoff_seconds": float("inf")}, {"backoff_seconds": True}):
            with self.assertRaises(ValueError):
                audit_retry.run_with_infra_retry(lambda: "ok", **bad_kw)  # type: ignore[arg-type]
        self.assertIn(("src/code_mower/audit_retry.py", "src/code_mower/audit_retry.py", "core"), package_manifest.PACKAGE_FILES)

    def test_claude_codex_and_antigravity_runner_wiring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            claude_cfg = claude_audit_pr.ClaudeAuditConfig("tok", {"owner/repo": tmp_path})
            with mock.patch.object(claude_audit_pr.shutil, "which", return_value="/usr/bin/claude"), mock.patch.object(audit_retry.time, "sleep") as sleep_mock:
                for first in (subprocess.TimeoutExpired(["claude"], 60), SimpleNamespace(returncode=1, stdout=json.dumps({"is_error": True, "api_error_status": 408, "result": "Request failed"}), stderr="")):
                    sleep_mock.reset_mock()
                    with mock.patch.object(claude_audit_pr, "run_subprocess_with_progress", side_effect=[first, SimpleNamespace(returncode=0, stdout=_claude_pass_stdout(), stderr="")]) as run_mock:
                        parsed, _, _ = claude_audit_pr.run_claude_audit(claude_cfg, "prompt")
                        self.assertEqual((parsed.verdict, run_mock.call_count, sleep_mock.call_count), ("PASS", 2, 1))
                sleep_mock.reset_mock()
                for non_retry_effect in (
                    SimpleNamespace(returncode=1, stdout=json.dumps({"is_error": True, "terminal_reason": "budget_exhausted"}), stderr=""),
                    SimpleNamespace(returncode=1, stdout=json.dumps({"is_error": True, "api_error_status": 401, "result": "Request failed"}), stderr=""),
                    subprocess.TimeoutExpired(["claude"], 60, output=json.dumps({"is_error": True, "api_error_status": 0, "http_status": 401, "result": "Request failed"}) + "\n" + json.dumps({"type": "heartbeat"})),
                    subprocess.TimeoutExpired(["claude"], 60, output='log\n{\n  "is_error": true,\n  "api_error_status": 401\n}\ntrailing'),
                    subprocess.TimeoutExpired(["claude"], 60, output=json.dumps({"is_error": True, "result": "Request failed · 401 unauthorized"})),
                    SimpleNamespace(returncode=137, stdout=json.dumps({"is_error": True, "error": {"type": "permission_error"}}), stderr="HTTP 503 Service Unavailable"),
                    subprocess.TimeoutExpired(["claude"], 60, output='{"is_error": true, "error": {"type": "authentication_error"'),
                    subprocess.TimeoutExpired(["claude"], 60, output=json.dumps({"is_error": True, "subtype": "error_max_budget_usd"})),
                ):
                    with mock.patch.object(claude_audit_pr, "run_subprocess_with_progress", side_effect=[non_retry_effect]) as run_mock:
                        parsed, _, _ = claude_audit_pr.run_claude_audit(claude_cfg, "prompt")
                        self.assertEqual((parsed.verdict, run_mock.call_count, sleep_mock.call_count), ("UNKNOWN", 1, 0))

            worktree = tmp_path / "wt"
            worktree.mkdir()
            codex_cfg, calls = codex_audit_pr.AuditConfig(github_token="", repo_paths={}, base_ref="origin/main"), 0

            def flaky_codex(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                nonlocal calls
                calls += 1
                out_path = Path(command[command.index("--output-last-message") + 1])
                if calls == 1:
                    out_path.write_text("stale partial", encoding="utf-8")
                    return subprocess.CompletedProcess(command, 1, stdout="", stderr="HTTP 503 Service Unavailable")
                self.assertFalse(out_path.exists())
                out_path.write_text("Clean review.", encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, stdout="Clean review.", stderr="")

            with mock.patch.object(codex_audit_pr, "_resolve_executable_path", return_value="codex"), mock.patch.object(audit_retry.time, "sleep") as sleep_mock:
                with mock.patch.object(codex_audit_pr, "run_subprocess_with_progress", side_effect=flaky_codex):
                    prose, _ = codex_audit_pr.run_codex_review(codex_cfg, worktree)
                    self.assertEqual((prose, calls, sleep_mock.call_count), ("Clean review.", 2, 1))
                sleep_mock.reset_mock()
                with mock.patch.object(codex_audit_pr, "run_subprocess_with_progress", return_value=subprocess.CompletedProcess(["codex"], 1, stdout="", stderr="401 Unauthorized")) as run_mock:
                    with self.assertRaises(subprocess.CalledProcessError):
                        codex_audit_pr.run_codex_review(codex_cfg, worktree)
                    self.assertEqual((run_mock.call_count, sleep_mock.call_count), (1, 0))

        pass_payload = {"returncode": 0, "verdict": {"verdict": "pass", "findings": []}, "diagnostics": {}, "stderr": "", "response_text": "{}", "parsed_response": {"verdict": "pass"}}
        transient_payload = {"returncode": 137, "verdict": {"verdict": "unknown", "findings": []}, "diagnostics": {}, "stderr": "killed", "response_text": "", "parsed_response": None}
        auth_payload = {"returncode": 1, "verdict": {"verdict": "unknown", "findings": []}, "diagnostics": {}, "stderr": "401 Unauthorized: login required", "response_text": "", "parsed_response": None}
        with mock.patch.object(audit_retry.time, "sleep") as sleep_mock, mock.patch.object(gemini_cli_audit_pr, "fetch_pull_request", return_value={"head": {"sha": "abc123"}}):
            for first, expected_reason, req_sha in ((transient_payload, "exit_137_sigkill", "   "), (subprocess.TimeoutExpired(["agy"], 60), "subprocess_timeout", None)):
                sleep_mock.reset_mock()
                with mock.patch.object(gemini_cli_audit_pr, "run_gemini_cli_audit", side_effect=[first, dict(pass_payload, diagnostics={})]) as run_mock:
                    res = antigravity_cli_audit_pr.run_antigravity_cli_audit(repo="owner/repo", pr_number=42, github_token="tok", allow_ambient_home=True, expected_head_sha=req_sha)
                    self.assertEqual((run_mock.call_count, sleep_mock.call_count, res["diagnostics"]["infra_retry_attempts"], res["diagnostics"]["infra_retry_reason"]), (2, 1, 2, expected_reason))  # type: ignore[index]
                    self.assertEqual([c.kwargs["expected_head_sha"] for c in run_mock.call_args_list], ["abc123", "abc123"])
            for env_payload, exp_reason in (
                (dict(transient_payload, returncode=1, stderr="", response_text=json.dumps({"status": "ERROR", "http_status": 503, "message": "failed"}), diagnostics={}), "http_503"),
                (dict(transient_payload, returncode=1, stderr="", response_text=json.dumps({"status": "ERROR", "message": "timeout"}), diagnostics={}), "timeout"),
            ):
                sleep_mock.reset_mock()
                with mock.patch.object(gemini_cli_audit_pr, "run_gemini_cli_audit", side_effect=[env_payload, dict(pass_payload, diagnostics={})]) as run_mock:
                    res = antigravity_cli_audit_pr.run_antigravity_cli_audit(repo="owner/repo", pr_number=42, github_token="tok", allow_ambient_home=True)
                    self.assertEqual((run_mock.call_count, res["diagnostics"]["infra_retry_reason"]), (2, exp_reason))  # type: ignore[index]
            sleep_mock.reset_mock()
            local_transient = dict(transient_payload, head_sha="local789", diagnostics={})
            with tempfile.TemporaryDirectory() as tmp_local, mock.patch.object(gemini_cli_audit_pr, "run_gemini_cli_audit", side_effect=[local_transient, dict(pass_payload, diagnostics={})]) as run_mock:
                antigravity_cli_audit_pr.run_antigravity_cli_audit(repo="owner/repo", pr_number=42, github_token="tok", allow_ambient_home=True, repo_path=Path(tmp_local), historical_calibration=True)
                self.assertEqual([c.kwargs["expected_head_sha"] for c in run_mock.call_args_list], [None, "local789"])
            with tempfile.TemporaryDirectory() as tmp_local, mock.patch.object(gemini_cli_audit_pr, "run_gemini_cli_audit", side_effect=subprocess.TimeoutExpired(["agy"], 60)) as run_mock:
                with self.assertRaises(subprocess.TimeoutExpired):
                    antigravity_cli_audit_pr.run_antigravity_cli_audit(repo="owner/repo", pr_number=42, github_token="tok", allow_ambient_home=True, repo_path=Path(tmp_local), historical_calibration=True)
                self.assertEqual(run_mock.call_count, 1)
            env_auth = dict(transient_payload, returncode=1, stderr="", response_text=json.dumps({"status": "ERROR", "code": "UNAUTHENTICATED", "http_status": 503, "message": "timed out"}), diagnostics={})
            for p_non_retry in (dict(auth_payload, diagnostics={}), env_auth):
                sleep_mock.reset_mock()
                with mock.patch.object(gemini_cli_audit_pr, "run_gemini_cli_audit", return_value=p_non_retry) as run_mock:
                    res = antigravity_cli_audit_pr.run_antigravity_cli_audit(repo="owner/repo", pr_number=42, github_token="tok", allow_ambient_home=True)
                    self.assertEqual((run_mock.call_count, sleep_mock.call_count, res["diagnostics"]["infra_retry_attempted"]), (1, 0, False))  # type: ignore[index]
            for non_retry_exc in (
                antigravity_cli_audit_pr.AntigravityCliHeadChangedError("head moved"),
                urllib.error.URLError("head recheck failed"),
                subprocess.TimeoutExpired(["agy"], 60, output=b"x" * 40000 + b'{\n  "error": {"code": 401, "status": "UNAUTHENTICATED"}\n}' + b"y" * 40000, stderr=b"warning: trailing stderr"),
                subprocess.TimeoutExpired(["agy"], 60, output=b'{"status": 401, "message": "partial'),
                subprocess.TimeoutExpired(["agy"], 60, output=json.dumps({"status": "ERROR", "message": "x" * 600 + " budget_exhausted"}).encode()),
            ):
                with mock.patch.object(gemini_cli_audit_pr, "run_gemini_cli_audit", side_effect=non_retry_exc) as run_mock:
                    with self.assertRaises(type(non_retry_exc)):
                        antigravity_cli_audit_pr.run_antigravity_cli_audit(repo="owner/repo", pr_number=42, github_token="tok", allow_ambient_home=True)
                    self.assertEqual((run_mock.call_count, sleep_mock.call_count), (1, 0))


if __name__ == "__main__":
    unittest.main()
