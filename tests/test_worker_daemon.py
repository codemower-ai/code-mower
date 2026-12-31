"""Offline tests for the single-process Code Mower audit worker daemon."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path: sys.path.insert(0, str(ROOT / "src"))  # noqa: E701
from code_mower import worker
from code_mower.github_app.webhook import verify_webhook_signature

SYNTHETIC_CRED = "cmw-unit-cred-01234"
def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()
def _create_remote_bare_repo(root: Path, *, pr_number: int = 42) -> tuple[Path, str]:
    remote, work = root / "remote.git", root / "seed"
    for d in (remote, work): d.mkdir(parents=True)  # noqa: E701
    _git(remote, "init", "--bare"); _git(work, "init")  # noqa: E702
    (work / "hello.txt").write_text("hello worker\n", encoding="utf-8")
    for args in (("add", "hello.txt"), ("commit", "-m", "initial commit"), ("remote", "add", "origin", remote.as_uri()), ("push", "origin", "HEAD:refs/heads/main", f"HEAD:refs/pull/{pr_number}/head")):
        _git(work, *args)
    return remote, _git(work, "rev-parse", "HEAD")
class _MockControlPlane:
    def __init__(self, *, cred: str, jobs: list[dict[str, Any]], cancel_fn: Callable[[], bool] | None = None, fail_verdicts_once: bool = False, reject_findings_400: bool = False, reject_lane_health_400: bool = False) -> None:
        self.cred, self.jobs, self.cancel_fn, self.fail_verdicts_once, self.reject_findings_400, self.reject_lane_health_400, self.requests, self.bad_auth, self._lock = cred, list(jobs), cancel_fn, fail_verdicts_once, reject_findings_400, reject_lane_health_400, [], [], threading.Lock()
        cp = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None: return  # noqa: A002, E704
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                ok = self.headers.get("Authorization") == f"Bearer {cp.cred}" and verify_webhook_signature(raw, self.headers.get(worker.SIGNATURE_HEADER), cp.cred)
                with cp._lock:
                    if not ok: cp.bad_auth.append(self.path); status, out = 401, b""  # noqa: E701, E702
                    elif self.path == "/audit-verdicts" and cp.fail_verdicts_once: cp.fail_verdicts_once, status, out = False, 503, b""  # noqa: E701
                    else:
                        body_obj = json.loads(raw.decode("utf-8"))
                        cp.requests.append((self.path, body_obj))
                        if self.path == "/audit-verdicts" and cp.reject_findings_400 and ("findings" in body_obj or "findings_truncated" in body_obj):
                            status, out = 400, json.dumps({"error": "invalid_audit_verdict"}).encode("utf-8")
                        elif self.path in {"/worker/claim", "/worker/heartbeat"} and cp.reject_lane_health_400 and "lane_health" in body_obj:
                            status, out = 400, json.dumps({"error": "unexpected_lane_health"}).encode("utf-8")
                        else:
                            resp = {"job": cp.jobs.pop(0) if cp.jobs else None} if self.path == "/worker/claim" else ({"ok": True, "cancelled": bool(cp.cancel_fn and cp.cancel_fn())} if self.path == "/worker/heartbeat" else ({"ok": True} if self.path == "/audit-verdicts" else None))
                            status, out = (404, b"") if resp is None else (200, json.dumps(resp).encode("utf-8"))
                self.send_response(status)
                if out: self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(out)))  # noqa: E701, E702
                self.end_headers()
                if out: self.wfile.write(out)  # noqa: E701
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url, self._thread = f"http://127.0.0.1:{self._server.server_port}", threading.Thread(target=self._server.serve_forever, daemon=True)
    def __enter__(self) -> _MockControlPlane:
        self._thread.start(); return self  # noqa: E702
    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown(); self._server.server_close(); self._thread.join(timeout=2.0)  # noqa: E702

class WorkerDaemonTests(unittest.TestCase):
    def test_load_worker_env_permissions_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, env_file = Path(tmp), Path(tmp) / "worker.env"
            env_file.write_text(f"# comment\nCODE_MOWER_WORKER_TOKEN={SYNTHETIC_CRED}\nOPENAI_API_KEY='synthetic-key'\n", encoding="utf-8")
            os.chmod(env_file, 0o600)
            parsed = worker.load_worker_env(env_file, env={})
            self.assertEqual((parsed[worker.WORKER_TOKEN_ENV_KEY], parsed["OPENAI_API_KEY"]), (SYNTHETIC_CRED, "synthetic-key"))
            os.chmod(env_file, 0o644); (link := root / "link.env").symlink_to(env_file)  # noqa: E702
            (bad := root / "bad.env").write_bytes(b"CODE_MOWER_WORKER_TOKEN=abc\r\n"); os.chmod(bad, 0o600)  # noqa: E702
            for path, pat in ((env_file, "unsafe owner/mode"), (link, "symlink"), (bad, "NUL or CR")):
                with self.assertRaisesRegex(worker.WorkerError, pat): worker.load_worker_env(path, env={})  # noqa: E701
    def test_validation_argv_and_strict_artifact_binding(self) -> None:
        for bad_url, allow_local in (("http://example.com", False), ("http://127.0.0.1:8080", False), ("https://user:pw@example.com", False)):
            with self.assertRaises(worker.WorkerError): worker.WorkerControlPlaneClient(bad_url, SYNTHETIC_CRED, allow_insecure_localhost=allow_local)  # noqa: E701
        for bad in ("../etc", "owner/..", "-bad/repo", "owner/-bad", "a/b/c"):
            with self.assertRaises(worker.WorkerError): worker.validate_repo_slug(bad)  # noqa: E701
        wt, art, sha = Path("/tmp/wt"), Path("/tmp/art"), "a" * 40
        for lane in ("codex", "claude", "antigravity"):
            self.assertEqual(worker.build_auditor_argv(lane, repo="acme/demo", pr_number=7, head_sha=sha, worktree_path=wt, artifact_dir=art)[1:6], ["-P", "-m", "code_mower.worker", "--exec-lane", lane])
        self.assertEqual(worker._sanitize_summary("clean pass 🚀", lane="codex", verdict="pass", findings_count=0), "clean pass")
        with tempfile.TemporaryDirectory() as tmp:
            adir = Path(tmp)
            for body, err_pat, ln in (({"verdict": "PASS"}, "invalid_verdict_artifact", "codex"), ({"repo": "acme/demo", "pr_number": 7, "head_sha": sha, "verdict": "PASS", "diff_truncated": True}, "inconclusive_verdict", "antigravity")):
                (adir / "verdict.json").write_text(json.dumps(body), encoding="utf-8")
                with self.assertRaisesRegex(worker.WorkerError, err_pat): worker._parse_verdict_artifact(adir, repo="acme/demo", pr_number=7, head_sha=sha, lane=ln)  # noqa: E701
    def test_end_to_end_claim_checkout_verdict_retry_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, sha = _create_remote_bare_repo(root, pr_number=42)
            probe_path, job = root / "probe.json", {"lease_token": "lease-e2e-1", "repo": "acme/demo", "pr_number": 42, "head_sha": sha, "lane": "codex"}
            def _cmd(_lane: str, *, worktree_path: Path, **_kw: Any) -> list[str]:
                script = f"import json, os, pathlib, subprocess; wt = pathlib.Path({str(worktree_path)!r}); art = pathlib.Path(os.environ['CODE_MOWER_WORKER_VERDICT_PATH']); has_base = subprocess.run(['git', '-C', str(wt), 'rev-parse', 'origin/main'], capture_output=True).returncode == 0; pathlib.Path({str(probe_path)!r}).write_text(json.dumps({{'cwd': os.getcwd(), 'wt': str(wt), 'home': os.environ['HOME'], 'has_token': 'CODE_MOWER_WORKER_TOKEN' in os.environ, 'openai': os.environ.get('OPENAI_API_KEY'), 'file_ok': (wt / 'hello.txt').read_text().strip() == 'hello worker', 'has_base': has_base}})); art.write_text(json.dumps({{'lane_id': 'codex', 'repo': 'acme/demo', 'pr_number': 42, 'head_sha_start': {sha!r}, 'head_sha_end': {sha!r}, 'verdict': 'PASS', 'summary': 'def leak(): print(1)', 'findings': []}}))"
                return [sys.executable, "-P", "-c", script]
            with _MockControlPlane(cred=SYNTHETIC_CRED, jobs=[job], fail_verdicts_once=True) as cp:
                daemon = worker.WorkerDaemon(client=worker.WorkerControlPlaneClient(cp.url, SYNTHETIC_CRED, allow_insecure_localhost=True), mirror_manager=worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri()), worker_id="test-worker-1", lanes=["codex"], worker_env={worker.WORKER_TOKEN_ENV_KEY: SYNTHETIC_CRED, "OPENAI_API_KEY": "synthetic-key"}, concurrency=1, wait_seconds=1, heartbeat_interval_seconds=5.0, command_builder=_cmd, source_home=root / "empty-home")
                results = daemon.run(once=True)
                self.assertEqual((cp.bad_auth, [(r.status, r.verdict) for r in results]), ([], [("completed", "pass")]))
                verdicts = [body for path, body in cp.requests if path == "/audit-verdicts"]
                self.assertEqual((len(verdicts), verdicts[0]["lease_token"], verdicts[0]["verdict"], verdicts[0]["findings_count"], verdicts[0]["summary"]), (1, "lease-e2e-1", "pass", 0, "codex audit pass (0 findings)"))
                self.assertRegex(verdicts[0]["digest"], r"^[0-9a-f]{64}$")
            probe = json.loads(probe_path.read_text(encoding="utf-8"))
            self.assertNotEqual(Path(probe["cwd"]).resolve(), Path(probe["wt"]).resolve())
            self.assertEqual((probe["has_token"], probe["openai"], probe["file_ok"], probe["has_base"]), (False, "synthetic-key", True, True))
            self.assertEqual((Path(probe["wt"]).exists(), Path(probe["home"]).exists(), (root / "mirrors" / "acme__demo.git").is_dir()), (False, False, True))
    def test_mid_audit_heartbeat_cancellation_kills_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, sha = _create_remote_bare_repo(root, pr_number=43)
            pids_file, job = root / "pids.json", {"lease_token": "lease-cancel-1", "repo": "acme/demo", "pr_number": 43, "head_sha": sha, "lane": "claude"}
            script = f"import json, os, pathlib, subprocess, sys, time; gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); pathlib.Path({str(pids_file)!r}).write_text(json.dumps([os.getpid(), gc.pid])); time.sleep(30)"
            with _MockControlPlane(cred=SYNTHETIC_CRED, jobs=[], cancel_fn=pids_file.exists) as cp:
                started = time.monotonic()
                res = worker.run_job(job, client=worker.WorkerControlPlaneClient(cp.url, SYNTHETIC_CRED, allow_insecure_localhost=True), mirror_manager=worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri()), worker_id="test-worker-2", worker_env={worker.WORKER_TOKEN_ENV_KEY: SYNTHETIC_CRED}, heartbeat_interval_seconds=0.1, job_timeout_seconds=15.0, kill_grace_seconds=0.3, command_builder=lambda _l, **_kw: [sys.executable, "-P", "-c", script], source_home=root / "empty-home")
                self.assertLess(time.monotonic() - started, 4.0)
                self.assertEqual((res.status, cp.bad_auth, [b for p, b in cp.requests if p == "/audit-verdicts"]), ("cancelled", [], []))
                self.assertTrue(any(p == "/worker/heartbeat" for p, _ in cp.requests))
            for pid in json.loads(pids_file.read_text(encoding="utf-8")):
                with self.assertRaises(ProcessLookupError): os.kill(pid, 0)  # noqa: E701
            orphan_file = root / "orphan.pid"
            orphan_script = f"import pathlib, subprocess, sys; gc = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)']); pathlib.Path({str(orphan_file)!r}).write_text(str(gc.pid))"
            p = subprocess.Popen([sys.executable, "-P", "-c", orphan_script], start_new_session=True)
            self.assertEqual(p.wait(timeout=5.0), 0)
            orphan_pid = int(orphan_file.read_text(encoding="utf-8"))
            os.kill(orphan_pid, 0)
            worker._terminate_process_group(p, grace_seconds=0.1)
            with self.assertRaises(ProcessLookupError): os.kill(orphan_pid, 0)  # noqa: E701
    def test_infra_error_on_crash_missing_artifact_and_token_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, sha = _create_remote_bare_repo(root, pr_number=44)
            seen = root / "seen_token.txt"
            crash = f"import os, pathlib, sys; pathlib.Path({str(seen)!r}).write_text(os.environ.get('CODE_MOWER_WORKER_TOKEN', 'ABSENT')); sys.exit(3)"
            with _MockControlPlane(cred=SYNTHETIC_CRED, jobs=[]) as cp:
                client, mirrors = worker.WorkerControlPlaneClient(cp.url, SYNTHETIC_CRED, allow_insecure_localhost=True), worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri())
                res1 = worker.run_job({"lease_token": "lease-crash", "repo": "acme/demo", "pr_number": 44, "head_sha": sha, "lane": "codex"}, client=client, mirror_manager=mirrors, worker_id="w-err", worker_env={worker.WORKER_TOKEN_ENV_KEY: SYNTHETIC_CRED}, command_builder=lambda _l, **_kw: [sys.executable, "-P", "-c", crash], source_home=root / "empty-home")
                res2 = worker.run_job({"lease_token": "lease-no-art", "repo": "acme/demo", "pr_number": 44, "head_sha": sha, "lane": "codex"}, client=client, mirror_manager=mirrors, worker_id="w-err", worker_env={worker.WORKER_TOKEN_ENV_KEY: SYNTHETIC_CRED}, command_builder=lambda _l, **_kw: [sys.executable, "-P", "-c", "pass"], source_home=root / "empty-home")
                self.assertEqual([(res1.status, res1.error_code), (res2.status, res2.error_code), seen.read_text(encoding="utf-8")], [("infra_error", "executor_failed"), ("infra_error", "missing_verdict_artifact"), "ABSENT"])
                self.assertEqual([(b["lease_token"], b["infra_error"], b["error_code"]) for p, b in cp.requests if p == "/audit-verdicts"], [("lease-crash", True, "executor_failed"), ("lease-no-art", True, "missing_verdict_artifact")])
                with self.assertRaisesRegex(worker.WorkerControlPlaneError, "rejected verdict"):
                    worker._submit_with_retry(type("_C", (), {"submit_verdict": lambda _s, _p: {"ok": False}})(), {})  # type: ignore[arg-type]
            env_f, ran, orig_run = root / "w.env", [], worker.WorkerDaemon.run
            env_f.write_text(f"CODE_MOWER_WORKER_TOKEN={SYNTHETIC_CRED}\n", encoding="utf-8"); os.chmod(env_f, 0o600)  # noqa: E702
            from unittest import mock
            try:
                worker.WorkerDaemon.run = lambda self, *, once=False: (ran.append((once, worker.read_worker_state(home=root))) or [])  # type: ignore[method-assign]
                with mock.patch.dict(os.environ, {"HOME": str(root)}, clear=False):
                    self.assertEqual(worker.run_worker_main(["--control-plane-url", "https://cp.example.com", "--env-file", str(env_f), "--lanes", "codex"]), 0)
            finally: worker.WorkerDaemon.run = orig_run  # type: ignore[method-assign]  # noqa: E701
            self.assertEqual((len(ran), ran[0][0], ran[0][1]["pid"], worker.read_worker_state(home=root)), (1, False, os.getpid(), None))
    def test_private_git_auth_lane_rejection_cancel_retry_and_bounded_results(self) -> None:
        mgr = worker.BareMirrorManager()
        gh_env, local_env = mgr._git_env(github_https=True, github_token=SYNTHETIC_CRED), mgr._git_env(github_https=False, github_token=SYNTHETIC_CRED)
        self.assertEqual((gh_env["GIT_CONFIG_COUNT"], gh_env["GIT_CONFIG_KEY_0"], gh_env["GIT_CONFIG_VALUE_0"], gh_env["GIT_CONFIG_KEY_1"], gh_env["GIT_CONFIG_VALUE_1"], gh_env["GIT_CONFIG_KEY_2"], gh_env[worker.GIT_TOKEN_ENV_KEY]), ("3", "credential.helper", "", "credential.https://github.com.helper", "", "credential.https://github.com.helper", SYNTHETIC_CRED))
        self.assertIn("x-access-token", gh_env["GIT_CONFIG_VALUE_2"])
        self.assertNotIn(SYNTHETIC_CRED, gh_env["GIT_CONFIG_VALUE_2"])
        self.assertTrue("GITHUB_TOKEN" not in gh_env and "GH_TOKEN" not in gh_env and "GIT_CONFIG_COUNT" not in local_env and worker.GIT_TOKEN_ENV_KEY not in local_env)
        for env_case in (worker.build_auditor_env("codex", home_env={"HOME": "/tmp/h"}, artifact_dir=Path("/tmp/a"), worker_env={"GH_TOKEN": SYNTHETIC_CRED, "GITHUB_TOKEN": SYNTHETIC_CRED, worker.GIT_TOKEN_ENV_KEY: SYNTHETIC_CRED}), worker.build_auditor_env("codex", home_env={"HOME": "/tmp/h"}, artifact_dir=Path("/tmp/a"), worker_env={}, ambient_env={"GH_TOKEN": SYNTHETIC_CRED, "GITHUB_TOKEN": SYNTHETIC_CRED, worker.GIT_TOKEN_ENV_KEY: SYNTHETIC_CRED})):
            self.assertTrue(all(k not in env_case for k in ("GITHUB_TOKEN", "GH_TOKEN", worker.GIT_TOKEN_ENV_KEY, worker.WORKER_TOKEN_ENV_KEY)))
        with tempfile.TemporaryDirectory() as tmp:
            root, seen_fetch, orig_sub = Path(tmp), [], worker.subprocess.run
            (gh_dir := root / ".config" / "gh").mkdir(parents=True)
            self.assertEqual(worker.build_auditor_env("codex", home_env={"HOME": "/tmp/h"}, artifact_dir=root, worker_env={}, ambient_env={}, source_home=root)["GH_CONFIG_DIR"], str(gh_dir))
            self.assertNotIn("GH_CONFIG_DIR", worker.build_auditor_env("codex", home_env={"HOME": "/tmp/h"}, artifact_dir=root, worker_env={}, ambient_env={}, source_home=root, has_github_token=True))
            fake_pw = type("_PW", (), {"run_git": staticmethod(lambda _rp, a, **_k: subprocess.CompletedProcess(a, 0, "https://github.com/acme/private.git\n" if a[:2] == ["remote", "get-url"] else "ok\n", ""))})()
            try:
                worker.subprocess.run = lambda cmd, **kw: seen_fetch.append((cmd, kw["env"])) or subprocess.CompletedProcess(cmd, 0, "", "")  # type: ignore[assignment]
                with worker._authenticated_pr_worktree_git(fake_pw, root, token=SYNTHETIC_CRED, gh_config_dir=str(gh_dir)):
                    fake_pw.run_git(root, ["fetch", "origin", "main"])
                    fake_pw.run_git(root, ["rev-parse", "HEAD"])
                with worker._authenticated_pr_worktree_git(fake_pw, root, token=None, gh_config_dir=str(gh_dir)):
                    fake_pw.run_git(root, ["fetch", "origin", "main"])
            finally: worker.subprocess.run = orig_sub  # type: ignore[assignment]  # noqa: E701
            self.assertEqual((len(seen_fetch), seen_fetch[0][1]["GIT_CONFIG_KEY_2"], seen_fetch[0][1][worker.GIT_TOKEN_ENV_KEY], "GH_TOKEN" in seen_fetch[0][1], seen_fetch[1][1]["GIT_CONFIG_VALUE_2"], seen_fetch[1][1]["GH_CONFIG_DIR"]), (2, "credential.https://github.com.helper", SYNTHETIC_CRED, False, "!gh auth git-credential", str(gh_dir)))
        cancel_ev, calls = threading.Event(), []
        class _FakeClient:
            def __init__(self, code: int, trigger_cancel: bool = False) -> None: self.code, self.trigger_cancel = code, trigger_cancel  # noqa: E704
            def submit_verdict(self, _p: Any) -> dict[str, Any]:
                calls.append(self.code)
                if self.trigger_cancel: cancel_ev.set()  # noqa: E701
                raise worker.WorkerControlPlaneError("err", status_code=self.code)
        self.assertIsNone(worker._submit_with_retry(_FakeClient(503, True), {}, cancel_event=cancel_ev))  # type: ignore[arg-type]
        with self.assertRaises(worker.WorkerControlPlaneError): worker._submit_with_retry(_FakeClient(409), {})  # type: ignore[arg-type]  # noqa: E701
        self.assertEqual(calls, [503, 409])
        with tempfile.TemporaryDirectory() as tmp:
            root, sha, invoked, orig_max, stop_ev = Path(tmp), "b" * 40, [], worker.MAX_RETAINED_RESULTS, threading.Event()
            jobs = [{"lease_token": f"l-{i}", "repo": "acme/demo", "pr_number": 50 + i, "head_sha": sha, "lane": "claude"} for i in range(3)]
            with _MockControlPlane(cred=SYNTHETIC_CRED, jobs=jobs) as cp:
                client = worker.WorkerControlPlaneClient(cp.url, SYNTHETIC_CRED, allow_insecure_localhost=True)
                orig_claim = client.claim
                client.claim = lambda *a, **kw: (res if (res := orig_claim(*a, **kw)) is not None else (stop_ev.set() or None))  # type: ignore[method-assign]
                try:
                    worker.MAX_RETAINED_RESULTS = 2
                    results = worker.WorkerDaemon(client=client, mirror_manager=worker.BareMirrorManager(root / "m"), worker_id="w-bound", lanes=["codex"], worker_env={worker.WORKER_TOKEN_ENV_KEY: SYNTHETIC_CRED}, concurrency=1, wait_seconds=1, stop_event=stop_ev, command_builder=lambda *_a, **_k: invoked.append(1) or ["true"]).run(once=False)
                finally: worker.MAX_RETAINED_RESULTS = orig_max  # noqa: E701
                verdicts = [b for p, b in cp.requests if p == "/audit-verdicts"]
                self.assertEqual((invoked, len(results), len(verdicts), all(b["error_code"] == "unsupported_lane" and b["infra_error"] for b in verdicts)), ([], 2, 3, True))

    def test_antigravity_ambient_home_requires_explicit_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, sha = _create_remote_bare_repo(root, pr_number=44)
            src_home = root / "real-home"
            src_home.mkdir(mode=0o700)
            for opt_in in (False, True):
                probe_path = root / f"probe-{opt_in}.json"
                wenv = {worker.WORKER_TOKEN_ENV_KEY: SYNTHETIC_CRED, **({worker.AMBIENT_ANTIGRAVITY_HOME_ENV_KEY: "1"} if opt_in else {})}
                job = {"lease_token": f"lease-agy-{opt_in}", "repo": "acme/demo", "pr_number": 44, "head_sha": sha, "lane": "antigravity"}
                script = f"import json, os, pathlib; pathlib.Path({str(probe_path)!r}).write_text(json.dumps({{'home': os.environ['HOME'], 'tmp': os.environ['TMPDIR'], 'flag': os.environ.get({worker.AMBIENT_ANTIGRAVITY_HOME_ENV_KEY!r})}})); pathlib.Path(os.environ['CODE_MOWER_WORKER_VERDICT_PATH']).write_text(json.dumps({{'lane_id': 'antigravity', 'repo': 'acme/demo', 'pr_number': 44, 'head_sha_start': {sha!r}, 'head_sha_end': {sha!r}, 'verdict': 'PASS', 'findings': [], 'diff_truncated': False, 'returncode': 0}}))"
                with _MockControlPlane(cred=SYNTHETIC_CRED, jobs=[]) as cp:
                    res = worker.run_job(job, client=worker.WorkerControlPlaneClient(cp.url, SYNTHETIC_CRED, allow_insecure_localhost=True), mirror_manager=worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri()), worker_id="w-agy", worker_env=wenv, heartbeat_interval_seconds=5.0, command_builder=lambda _l, _s=script, **_kw: [sys.executable, "-P", "-c", _s], source_home=src_home, allowed_lanes=["antigravity"])
                self.assertEqual((res.status, res.verdict), ("completed", "pass"))
                probe = json.loads(probe_path.read_text(encoding="utf-8"))
                self.assertFalse(Path(probe["tmp"]).exists() or Path(probe["tmp"]).is_relative_to(src_home))
                if opt_in:
                    self.assertEqual((probe["home"], probe["flag"], src_home.exists()), (str(src_home), "1", True))
                else:
                    self.assertEqual((probe["home"] != str(src_home), Path(probe["home"]).exists(), probe["flag"]), (True, False, None))

    def test_blocked_verdict_extracts_sanitized_findings_and_posts_to_control_plane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = "d" * 40
            adir = root / "art"
            adir.mkdir()
            raw_findings = [
                {"severity": "P2", "title": "Low priority issue", "file": "/opt/private/mod.py", "line": 5, "fix_hint": "x = 1; print(2)"},
                {"severity": "P0", "title": "Critical auth flaw", "file": "/tmp/codex-audit-abc123/wt/src/auth.py", "line": 21, "recommendation": "Verify HMAC before parsing JSON"},
                {"severity": "INFO", "title": "Unknown severity note", "file": "src/info.py", "line": 2},
                *[{"severity": "P3", "title": f"Minor note {i}", "file": f"src/f{i}.py", "line": i} for i in range(1, 11)],
            ]
            # Fail-closed default: without include_structured_findings=True, findings stay metadata-only.
            (adir / "verdict.json").write_text(json.dumps({"repo": "acme/demo", "pr_number": 9, "head_sha": sha, "lane": "codex", "verdict": {"verdict": "blocked", "summary": "Found critical issues", "findings": raw_findings}}), encoding="utf-8")
            meta_only = worker._parse_verdict_artifact(adir, repo="acme/demo", pr_number=9, head_sha=sha, lane="codex")
            self.assertEqual((meta_only.verdict, meta_only.findings_count, meta_only.findings, meta_only.findings_truncated), ("blocked", 13, None, False))
            # Opt-in enabled: stable decision IDs preserved, worktree stripped, unsafe fix_hint dropped, unknown severity still counted.
            (adir / "verdict.json").write_text(json.dumps({"repo": "acme/demo", "pr_number": 9, "head_sha": sha, "lane": "codex", "include_structured_findings": True, "verdict": {"verdict": "blocked", "summary": "Found critical issues", "findings": raw_findings}}), encoding="utf-8")
            parsed = worker._parse_verdict_artifact(adir, repo="acme/demo", pr_number=9, head_sha=sha, lane="codex")
            self.assertEqual((parsed.verdict, parsed.findings_count, parsed.findings_truncated, len(parsed.findings or ())), ("blocked", 13, True, 10))
            assert parsed.findings is not None
            self.assertRegex(parsed.findings[0]["finding_id"], r"^codex:[0-9a-f]{12,24}$")
            self.assertEqual({k: v for k, v in parsed.findings[0].items() if k != "finding_id"}, {"severity": "P0", "file": "src/auth.py", "line": 21, "title": "Critical auth flaw", "fix_hint": "Verify HMAC before parsing JSON"})
            self.assertRegex(parsed.findings[1]["finding_id"], r"^codex:[0-9a-f]{12,24}$")
            self.assertEqual({k: v for k, v in parsed.findings[1].items() if k != "finding_id"}, {"severity": "P2", "file": "[redacted-path]", "line": 5, "title": "Low priority issue"})
            (adir / "verdict.json").write_text(json.dumps({"repo": "acme/demo", "pr_number": 9, "head_sha": sha, "lane": "antigravity", "include_structured_findings": True, "diff_truncated": True, "verdict": "BLOCKED", "findings": [{"severity": "P1", "title": 'Drop "line1\nsecret-ml" check', "file": "src/a.py", "line": 3, "fix_hint": "Don't waive stale check runs", "detail": "Do not leak free-form detail prose"}, {"severity": "P2", "title": "Drop 'foo\u2019sec' token", "file": "src/b.py", "line": 4, "fix_hint": "Don\u2019t leak unicode apostrophe", "detail": "Free-form detail prose must stay local"}, {"severity": "P2", "title": "Drop 'sec-q'! and avoid ``sec-bt`tok``", "file": "src/d.py", "line": 6, "fix_hint": "Remove hardcoded credential `short-secret` before merge"}, {"severity": "P2", "title": 'Drop \u275dorn-sec\u275e and \u300ccjk-sec\u300d', "file": "src/e.py", "line": 7, "fix_hint": "Remove \u201csecret-val\u201d from handler"}, {"severity": "P2", "title": 'avoid ``sec-dbl`` and "a\\"sec-esc\\"b"', "file": "src/f.py", "line": 8}]}), encoding="utf-8")
            agy_parsed = worker._parse_verdict_artifact(adir, repo="acme/demo", pr_number=9, head_sha=sha, lane="antigravity")
            assert agy_parsed.findings is not None
            self.assertRegex(agy_parsed.findings[0]["finding_id"], r"^antigravity-cli:[0-9a-f]{12,24}$")
            self.assertTrue(agy_parsed.findings_truncated and "secret-ml" not in agy_parsed.findings[0]["title"] and agy_parsed.findings[0].get("fix_hint") == "Don't waive stale check runs" and all("sec" not in agy_parsed.findings[i]["title"] for i in (1, 2, 4)) and all(s not in agy_parsed.findings[3]["title"] for s in ("orn-sec", "cjk-sec")) and all("fix_hint" not in agy_parsed.findings[i] for i in (1, 2, 3)))
            (adir / "verdict.json").write_text(json.dumps({"repo": "acme/demo", "pr_number": 9, "head_sha": sha, "lane": "codex", "include_structured_findings": True, "verdict": "BLOCKED", "comment_body": "- [P1] Drop \u201csecret-fb\u201d token \u2014 src/a.py:9\n"}), encoding="utf-8")
            fb_parsed = worker._parse_verdict_artifact(adir, repo="acme/demo", pr_number=9, head_sha=sha, lane="codex")
            self.assertTrue(fb_parsed.findings and fb_parsed.findings_truncated and "secret-fb" not in fb_parsed.findings[0]["title"])
            remote, real_sha = _create_remote_bare_repo(root, pr_number=45)
            job = {"lease_token": "lease-blocked-1", "repo": "acme/demo", "pr_number": 45, "head_sha": real_sha, "lane": "claude"}
            script = f"import json, os, pathlib; pathlib.Path(os.environ['CODE_MOWER_WORKER_VERDICT_PATH']).write_text(json.dumps({{'lane_id': 'claude', 'repo': 'acme/demo', 'pr_number': 45, 'head_sha_start': {real_sha!r}, 'head_sha_end': {real_sha!r}, 'verdict': 'BLOCKED', 'summary': 'One blocking defect', 'include_structured_findings': True, 'findings': [{{'severity': 'P1', 'title': 'Unhandled error', 'file': 'hello.txt', 'line': 1, 'fix_hint': 'Handle empty input cleanly'}}], 'findings_total': 1}}))"
            with _MockControlPlane(cred=SYNTHETIC_CRED, jobs=[]) as cp:
                res = worker.run_job(job, client=worker.WorkerControlPlaneClient(cp.url, SYNTHETIC_CRED, allow_insecure_localhost=True), mirror_manager=worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri()), worker_id="w-blk", worker_env={worker.WORKER_TOKEN_ENV_KEY: SYNTHETIC_CRED}, heartbeat_interval_seconds=5.0, command_builder=lambda _l, **_kw: [sys.executable, "-P", "-c", script], source_home=root / "empty-home")
                self.assertEqual((res.status, res.verdict), ("completed", "blocked"))
                posted = [b for p, b in cp.requests if p == "/audit-verdicts"][0]
                self.assertEqual(posted["findings_truncated"], False)
                self.assertRegex(posted["findings"][0]["finding_id"], r"^claude:[0-9a-f]{12,24}$")
                self.assertEqual({k: v for k, v in posted["findings"][0].items() if k != "finding_id"}, {"severity": "P1", "file": "hello.txt", "line": 1, "title": "Unhandled error", "fix_hint": "Handle empty input cleanly"})
            # Rolling-upgrade compatibility: un-upgraded control plane returning 400 falls back to metadata-only verdict.
            with _MockControlPlane(cred=SYNTHETIC_CRED, jobs=[], reject_findings_400=True) as old_cp:
                res_old = worker.run_job(job, client=worker.WorkerControlPlaneClient(old_cp.url, SYNTHETIC_CRED, allow_insecure_localhost=True), mirror_manager=worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri()), worker_id="w-old", worker_env={worker.WORKER_TOKEN_ENV_KEY: SYNTHETIC_CRED}, heartbeat_interval_seconds=5.0, command_builder=lambda _l, **_kw: [sys.executable, "-P", "-c", script], source_home=root / "empty-home")
                self.assertEqual((res_old.status, res_old.verdict), ("completed", "blocked"))
                verdict_posts = [b for p, b in old_cp.requests if p == "/audit-verdicts"]
                self.assertEqual((len(verdict_posts), "findings" in verdict_posts[0], "findings" in verdict_posts[-1], verdict_posts[-1]["findings_count"]), (3, True, False, 1))

    def test_default_branch_structured_findings_opt_in_ignores_non_default_pr_base(self) -> None:
        from code_mower import config as cm_config
        from code_mower.provider_runners import pr_worktree
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, _ = _create_remote_bare_repo(root, pr_number=50)
            clone = root / "clone"
            _git(root, "clone", "-b", "main", remote.as_uri(), str(clone))
            # Default branch `main` has include_structured_findings: false; non-default PR base `feature-base` sets it true.
            pol = clone / ".code-mower" / "policy.yml"
            pol.parent.mkdir(parents=True, exist_ok=True)
            pol.write_text("version: 2\npreset: team\npublication:\n  include_structured_findings: false\n", encoding="utf-8")
            _git(clone, "add", ".code-mower/policy.yml"); _git(clone, "commit", "-m", "main opt-out"); _git(clone, "push", "origin", "HEAD:refs/heads/main")  # noqa: E702
            _git(clone, "checkout", "-b", "feature-base")
            pol.write_text("version: 2\npreset: team\npublication:\n  include_structured_findings: true\n", encoding="utf-8")
            _git(clone, "add", ".code-mower/policy.yml"); _git(clone, "commit", "-m", "feature opt-in"); _git(clone, "push", "origin", "HEAD:refs/heads/feature-base")  # noqa: E702
            pr_meta_opt_out = {"base": {"ref": "feature-base", "repo": {"default_branch": "main"}}}
            self.assertFalse(worker._read_default_branch_include_structured_findings(pr_meta_opt_out, clone, pr_worktree=pr_worktree, cm_config=cm_config))
            # Missing, unsafe, or non-existent default branch fails closed to False.
            for bad_meta in ({}, {"base": {"repo": {"default_branch": "../bad"}}}, {"base": {"repo": {"default_branch": "nonexistent"}}}):
                self.assertFalse(worker._read_default_branch_include_structured_findings(bad_meta, clone, pr_worktree=pr_worktree, cm_config=cm_config))
            # Opt-in on default branch `main` returns True even when PR base is a non-default branch.
            _git(clone, "checkout", "main")
            pol.write_text("version: 2\npreset: team\npublication:\n  include_structured_findings: true\n", encoding="utf-8")
            _git(clone, "add", ".code-mower/policy.yml"); _git(clone, "commit", "-m", "main opt-in"); _git(clone, "push", "origin", "HEAD:refs/heads/main")  # noqa: E702
            _git(clone, "checkout", "feature-base")
            self.assertTrue(worker._read_default_branch_include_structured_findings(pr_meta_opt_out, clone, pr_worktree=pr_worktree, cm_config=cm_config))

    def test_default_branch_structured_findings_opt_in_supports_policy_v2(self) -> None:
        from code_mower import config as cm_config
        from code_mower.provider_runners import pr_worktree
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, _ = _create_remote_bare_repo(root, pr_number=51)
            clone = root / "clone"
            _git(root, "clone", "-b", "main", remote.as_uri(), str(clone))
            pol = clone / ".code-mower" / "policy.yml"
            pol.parent.mkdir(parents=True, exist_ok=True)
            pr_meta = {"base": {"ref": "main", "repo": {"default_branch": "main"}}}
            for label, body, expected in (
                ("solo_omitted", "version: 2\npreset: solo\n", True),
                ("team_omitted", "version: 2\npreset: team\n", True),
                ("regulated_omitted", "version: 2\npreset: regulated\n", False),
                ("team_false", "version: 2\npreset: team\npublication:\n  include_structured_findings: false\n", False),
                ("regulated_true", "version: 2\npreset: regulated\npublication:\n  include_structured_findings: true\n", True),
            ):
                with self.subTest(case=label):
                    pol.write_text(body, encoding="utf-8")
                    _git(clone, "add", ".code-mower/policy.yml"); _git(clone, "commit", "-m", f"policy {label}"); _git(clone, "push", "origin", "HEAD:refs/heads/main")  # noqa: E702
                    self.assertIs(worker._read_default_branch_include_structured_findings(pr_meta, clone, pr_worktree=pr_worktree, cm_config=cm_config), expected)

    def test_per_lease_clone_token_git_auth_isolation_and_redaction(self) -> None:
        import io
        from unittest import mock
        clone_tok, static_tok = "ghs_lease_clone_secret_987", "ghp_static_fallback_123"
        cred_env = worker._github_git_env(github_https=True, github_token=clone_tok, base_env={"PATH": "/usr/bin:/bin"})
        fill_ok = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n", text=True, capture_output=True, env=cred_env, check=True)
        fill_other = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=evil.example.com\n\n", text=True, capture_output=True, env=cred_env, check=False)
        self.assertTrue("username=x-access-token\n" in fill_ok.stdout and f"password={clone_tok}\n" in fill_ok.stdout and fill_other.returncode != 0 and clone_tok not in (fill_other.stdout + fill_other.stderr))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, sha = _create_remote_bare_repo(root, pr_number=60)
            seen_checkout_tokens, seen_popen = [], []
            mirrors = worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri(), github_token=static_tok)
            orig_checkout = mirrors.checkout
            mirrors.checkout = lambda repo, **kw: (seen_checkout_tokens.append(kw.get("github_token")), orig_checkout(repo, **kw))[1]  # type: ignore[method-assign]
            class _FakeProc:
                pid, returncode = 999999, 0
                def __init__(self, argv: list[str], env: dict[str, str], stdin_mode: Any) -> None:
                    self.written = bytearray()
                    self.stdin = type("_Buf", (), {"write": lambda _s, d: (self.written.extend(d), len(d))[1], "flush": lambda _s: None, "close": lambda _s: None})() if stdin_mode == subprocess.PIPE else None
                    vpath = Path(env[worker.VERDICT_PATH_ENV_KEY]); vpath.parent.mkdir(parents=True, exist_ok=True)  # noqa: E702
                    vpath.write_text(json.dumps({"lane_id": "codex", "repo": "acme/demo", "pr_number": 60, "head_sha_start": sha, "head_sha_end": sha, "verdict": "PASS", "findings": []}), encoding="utf-8")
                    seen_popen.append({"argv": argv, "env": env, "proc": self})
                def poll(self) -> int: return 0  # noqa: E704
            with _MockControlPlane(cred=SYNTHETIC_CRED, jobs=[]) as cp, mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GITHUB_TOKEN", None); os.environ.pop("GH_TOKEN", None)  # noqa: E702
                client, orig_popen = worker.WorkerControlPlaneClient(cp.url, SYNTHETIC_CRED, allow_insecure_localhost=True), subprocess.Popen
                with mock.patch.object(worker.subprocess, "Popen", side_effect=lambda argv, **kw: _FakeProc(argv, kw["env"], kw.get("stdin")) if "--exec-lane" in argv else orig_popen(argv, **kw)):
                    res1 = worker.run_job({"lease_token": "l-clone-1", "repo": "acme/demo", "pr_number": 60, "head_sha": sha, "lane": "codex", "clone_token": clone_tok}, client=client, mirror_manager=mirrors, worker_id="w-tok", worker_env={worker.WORKER_TOKEN_ENV_KEY: SYNTHETIC_CRED, "GITHUB_TOKEN": static_tok}, heartbeat_interval_seconds=5.0, source_home=root / "empty-home")
                    res2 = worker.run_job({"lease_token": "l-clone-2", "repo": "acme/demo", "pr_number": 60, "head_sha": sha, "lane": "codex", "clone_token": clone_tok}, client=client, mirror_manager=mirrors, worker_id="w-tok", worker_env={worker.WORKER_TOKEN_ENV_KEY: SYNTHETIC_CRED}, heartbeat_interval_seconds=5.0, source_home=root / "empty-home")
            self.assertEqual([(res1.status, res1.verdict), (res2.status, res2.verdict), seen_checkout_tokens], [("completed", "pass"), ("completed", "pass"), [clone_tok, clone_tok]])
            for call in seen_popen:
                self.assertTrue("--github-token-stdin" in call["argv"] and clone_tok not in " ".join(call["argv"]) and bytes(call["proc"].written).decode("utf-8").strip() == clone_tok and all(k not in call["env"] for k in ("GITHUB_TOKEN", "GH_TOKEN", worker.GIT_TOKEN_ENV_KEY, worker.WORKER_TOKEN_ENV_KEY, "GH_CONFIG_DIR")))
            self.assertNotIn(clone_tok, (root / "mirrors" / "acme__demo.git" / "config").read_text(encoding="utf-8"))
            with mock.patch.object(sys, "stdin", io.StringIO(f"{clone_tok}\n")), mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", side_effect=RuntimeError(f"boom {clone_tok}")), mock.patch.dict(os.environ, {worker.GIT_TOKEN_ENV_KEY: clone_tok, "GITHUB_TOKEN": static_tok}, clear=False):
                with self.assertRaises(worker.WorkerError) as err_ctx: worker._exec_lane_job("codex", repo="acme/demo", pr_number=60, head_sha=sha, repo_path=root, verdict_out=root / "v.json", github_token_stdin=True)  # noqa: E701
                self.assertTrue(clone_tok not in str(err_ctx.exception) and "[REDACTED]" in str(err_ctx.exception) and all(k not in os.environ for k in ("GITHUB_TOKEN", "GH_TOKEN", worker.GIT_TOKEN_ENV_KEY)))
            fake_pw = type("_PW", (), {"run_git": staticmethod(lambda _rp, a, **_k: subprocess.CompletedProcess(a, 0, "https://github.com/acme/private.git\n", ""))})()
            with mock.patch.object(worker.subprocess, "run", side_effect=subprocess.CalledProcessError(128, ["git"], stderr=f"fatal: bad auth {clone_tok}")), worker._authenticated_pr_worktree_git(fake_pw, root, token=clone_tok, gh_config_dir=None), self.assertRaises(subprocess.CalledProcessError) as git_err:
                fake_pw.run_git(root, ["fetch", "origin", "main"])
            self.assertTrue(clone_tok not in str(git_err.exception.stderr) and "[REDACTED]" in str(git_err.exception.stderr))

    def test_exec_lane_job_behind_main_base_sha_policy_and_fail_closed(self) -> None:
        from unittest import mock
        from code_mower import claude_audit_pr, codex_audit_pr
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, _ = _create_remote_bare_repo(root, pr_number=71)
            seed = root / "seed"
            pol = seed / ".code-mower" / "policy.yml"
            pol.parent.mkdir(parents=True, exist_ok=True)
            pol.write_text("version: 2\npreset: solo\n", encoding="utf-8")
            _git(seed, "add", ".code-mower/policy.yml"); _git(seed, "commit", "-m", "main solo policy"); _git(seed, "push", "origin", "HEAD:refs/heads/main")  # noqa: E702
            old_base_sha = _git(seed, "rev-parse", "HEAD")
            # Open PR #71 from old_base_sha.
            _git(seed, "checkout", "-b", "pr-71", old_base_sha)
            (seed / "pr_only.txt").write_text("pr change\n", encoding="utf-8")
            _git(seed, "add", "pr_only.txt"); _git(seed, "commit", "-m", "pr change"); _git(seed, "push", "origin", "HEAD:refs/pull/71/head")  # noqa: E702
            pr_head_sha = _git(seed, "rev-parse", "HEAD")
            # Advance main to tighten policy to team (P0/P1/P2 blockers) so PR #71 is behind main.
            _git(seed, "checkout", "main")
            pol.write_text("version: 2\npreset: team\n", encoding="utf-8")
            (seed / "main_only.txt").write_text("merged on main\n", encoding="utf-8")
            _git(seed, "add", ".code-mower/policy.yml", "main_only.txt"); _git(seed, "commit", "-m", "main team policy"); _git(seed, "push", "origin", "HEAD:refs/heads/main")  # noqa: E702
            new_base_sha = _git(seed, "rev-parse", "HEAD")
            # Create a diverged commit not in origin/main ancestry.
            _git(seed, "checkout", "-b", "diverged-base", old_base_sha)
            (seed / "diverged.txt").write_text("diverged\n", encoding="utf-8")
            _git(seed, "add", "diverged.txt"); _git(seed, "commit", "-m", "diverged base")  # noqa: E702
            diverged_sha = _git(seed, "rev-parse", "HEAD")
            _git(seed, "push", "origin", f"{diverged_sha}:refs/heads/diverged-base")
            mirrors = worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri())
            with mirrors.checkout("acme/demo", pr_number=71, head_sha=pr_head_sha, worktree_root=root) as wt:
                captured: list[tuple[str, Any]] = []
                def _fake_codex(cfg: Any, repo: str, pr_n: int) -> Any:
                    captured.append(("codex", cfg))
                    return type("_R", (), {"repo": repo, "pr_number": pr_n, "head_sha_start": pr_head_sha, "head_sha_end": pr_head_sha, "verdict": "PASS", "parsed": None})()
                def _fake_claude(cfg: Any, repo: str, pr_n: int) -> Any:
                    captured.append(("claude", cfg))
                    return type("_R", (), {"repo": repo, "pr_number": pr_n, "head_sha_start": pr_head_sha, "head_sha_end": pr_head_sha, "verdict": "PASS", "parsed": None})()
                def _fake_agy(**kw: Any) -> dict[str, Any]:
                    captured.append(("antigravity", kw))
                    return {"repo": "acme/demo", "pr_number": 71, "head_sha": pr_head_sha, "head_sha_end": pr_head_sha, "returncode": 0, "diagnostics": {"diff_truncated": False}, "verdict": {"verdict": "blocked", "summary": "p2", "findings": [{"severity": "P2", "title": "Need check", "file": "pr_only.txt", "line": 1}], "parse_failed": False}}
                # 1. Exact match (base.sha == new_base_sha) succeeds.
                exact_meta = {"base": {"ref": "main", "sha": new_base_sha, "repo": {"default_branch": "main"}}, "head": {"sha": pr_head_sha}}
                with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=exact_meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=new_base_sha), mock.patch.object(codex_audit_pr, "audit_pr", side_effect=_fake_codex):
                    self.assertEqual(worker._exec_lane_job_with_token("codex", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=71, head_sha=pr_head_sha, repo_path=wt, verdict_out=root / "v-exact.json"), 0)
                self.assertEqual((captured[-1][1].policy_profile, captured[-1][1].blocker_severities), ("team", frozenset({"P0", "P1", "P2"})))
                # 2. Behind-main PR (old_base_sha is strict ancestor of origin/main new_base_sha): succeeds and reads trusted policy from latest origin/main (team / P2), NOT stale solo old_base_sha.
                behind_meta = {"base": {"ref": "main", "sha": old_base_sha, "repo": {"default_branch": "main"}}, "head": {"sha": pr_head_sha}}
                _git(wt, "update-ref", "refs/remotes/origin/main", old_base_sha)  # Even when local origin/main starts stale at old_base_sha, revalidation triggers fetch to new_base_sha.
                with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=behind_meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=new_base_sha), mock.patch.object(codex_audit_pr, "audit_pr", side_effect=_fake_codex), mock.patch.object(claude_audit_pr, "audit_pr", side_effect=_fake_claude), mock.patch("code_mower.antigravity_cli_audit_pr.run_antigravity_cli_audit", side_effect=_fake_agy):
                    for lane in ("codex", "claude", "antigravity"):
                        out_p = root / f"v-{lane}.json"
                        self.assertEqual(worker._exec_lane_job_with_token(lane, token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=71, head_sha=pr_head_sha, repo_path=wt, verdict_out=out_p), 0)
                self.assertEqual([(c[0], c[1].base_ref, c[1].verified_base_sha, c[1].policy_profile, c[1].blocker_severities) for c in captured[-3:-1]], [("codex", "origin/main", new_base_sha, "team", frozenset({"P0", "P1", "P2"})), ("claude", "origin/main", new_base_sha, "team", frozenset({"P0", "P1", "P2"}))])
                self.assertEqual(captured[-1][1]["base_ref"], new_base_sha)
                # Antigravity P2 finding is BLOCKED under latest origin/main team policy (would have been PASS under stale solo old_base_sha).
                self.assertEqual(json.loads((root / "v-antigravity.json").read_text(encoding="utf-8"))["verdict"], "BLOCKED")
                # Pinned verified_base succeeds when live target still equals new_base_sha (diffing ONLY pr_only.txt), and fails closed if live target moves or PR base diverges/retargets.
                diff_ctx = claude_audit_pr._build_diff_context(wt, 71, new_base_sha, 180_000, pr_head_sha, expected_base_sha=old_base_sha, expected_base_ref="main", revalidate_base_sha=lambda: new_base_sha, allow_verified_local_sha=True)
                self.assertEqual((diff_ctx.fetched_base_ref, diff_ctx.changed_files), (new_base_sha, ("pr_only.txt",)))
                self.assertEqual(codex_audit_pr._fetch_base_ref(wt, new_base_sha, expected_base_sha=old_base_sha, expected_base_ref="main", revalidate_base_sha=lambda: new_base_sha, allow_verified_local_sha=True), new_base_sha)
                _git(seed, "checkout", "main")
                (seed / "later_main.txt").write_text("later commit on main\n", encoding="utf-8")
                _git(seed, "add", "later_main.txt"); _git(seed, "commit", "-m", "later main commit"); _git(seed, "push", "origin", "HEAD:refs/heads/main")  # noqa: E702
                later_main_sha = _git(seed, "rev-parse", "HEAD")
                with self.assertRaises(ValueError):
                    claude_audit_pr._build_diff_context(wt, 71, new_base_sha, 180_000, pr_head_sha, expected_base_sha=old_base_sha, expected_base_ref="main", revalidate_base_sha=lambda: later_main_sha, allow_verified_local_sha=True)
                with self.assertRaises(ValueError):
                    codex_audit_pr._fetch_base_ref(wt, new_base_sha, expected_base_sha=old_base_sha, expected_base_ref="main", revalidate_base_sha=lambda: later_main_sha, allow_verified_local_sha=True)
                with self.assertRaises(ValueError):
                    claude_audit_pr._build_diff_context(wt, 71, new_base_sha, 180_000, pr_head_sha, expected_base_sha=diverged_sha, expected_base_ref="main", allow_verified_local_sha=True)
                with self.assertRaises(ValueError):
                    codex_audit_pr._fetch_base_ref(wt, new_base_sha, expected_base_sha=diverged_sha, expected_base_ref="main", allow_verified_local_sha=True)
                # Retargeting PR base branch (main -> release/1.0 with an ancestor base.sha) fails closed in both codex_audit_pr and claude_audit_pr.
                retargeted_meta = {"number": 71, "title": "t", "state": "open", "base": {"ref": "release/1.0", "sha": old_base_sha, "repo": {"default_branch": "main"}}, "head": {"sha": pr_head_sha}}
                with mock.patch.object(codex_audit_pr, "preflight_codex_cli", return_value="0.0.0"), mock.patch.object(codex_audit_pr, "fetch_pull_request", return_value=retargeted_meta), mock.patch.object(codex_audit_pr, "_fetch_pr_head"):
                    with self.assertRaisesRegex(ValueError, "does not match verified base ref"):
                        codex_audit_pr.audit_pr(codex_audit_pr.AuditConfig(github_token="tok-123", repo_paths={"acme/demo": wt}, base_ref="origin/main", verified_base_sha=new_base_sha, disable_venv=True, dry_run=True), "acme/demo", 71)
                with mock.patch.object(claude_audit_pr, "fetch_pull_request", return_value=retargeted_meta):
                    with self.assertRaisesRegex(ValueError, "does not match verified base ref"):
                        claude_audit_pr.audit_pr(claude_audit_pr.ClaudeAuditConfig(github_token="tok-123", repo_paths={"acme/demo": wt}, base_ref="origin/main", verified_base_sha=new_base_sha, dry_run=True), "acme/demo", 71)
                # 3. Fail closed when live branch head is unavailable, local base is behind PR base SHA, stale fallback matches old base.sha while live branch advanced, diverged/force-pushed, unverified descendant, or unknown.
                for unavailable_live in (None, ""):
                    with self.subTest(unavailable_live=unavailable_live):
                        with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=exact_meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=unavailable_live):
                            with self.assertRaisesRegex(worker.WorkerError, "GitHub base branch head SHA unavailable"):
                                worker._exec_lane_job_with_token("codex", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=71, head_sha=pr_head_sha, repo_path=wt, verdict_out=root / "v-unavail.json")
                for label, mock_base_sha, mock_fetched, mock_live in (
                    ("stale_local_behind_pr_base", new_base_sha, old_base_sha, old_base_sha),
                    ("stale_fallback_matches_old_base_sha_behind_live", old_base_sha, old_base_sha, new_base_sha),
                    ("diverged_force_pushed", diverged_sha, new_base_sha, new_base_sha),
                    ("unverified_local_descendant", old_base_sha, new_base_sha, old_base_sha),
                    ("unknown_spoofed_base", "d" * 40, new_base_sha, new_base_sha),
                ):
                    with self.subTest(case=label):
                        bad_meta = {"base": {"ref": "main", "sha": mock_base_sha, "repo": {"default_branch": "main"}}, "head": {"sha": pr_head_sha}}
                        with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=bad_meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=mock_live), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=mock_fetched):
                            with self.assertRaisesRegex(worker.WorkerError, "local base revision does not match PR base SHA"):
                                worker._exec_lane_job_with_token("codex", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=71, head_sha=pr_head_sha, repo_path=wt, verdict_out=root / f"v-{label}.json")
                # 4. Missing, padded, prefixed, or unsafe PR base.ref fails closed without normalizing or falling back to origin/main.
                for bad_ref in ("", " main ", "refs/heads/main", "HEAD", "refs/pull/71/head", "../main", old_base_sha):
                    with self.subTest(bad_ref=bad_ref):
                        missing_ref_meta = {"base": {"ref": bad_ref, "sha": old_base_sha, "repo": {"default_branch": "main"}}, "head": {"sha": pr_head_sha}}
                        with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=missing_ref_meta):
                            with self.assertRaisesRegex(worker.WorkerError, "valid base.ref and base.sha"):
                                worker._exec_lane_job_with_token("codex", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=71, head_sha=pr_head_sha, repo_path=wt, verdict_out=root / "v-bad-ref.json")

    def test_worker_state_atomic_persistence_security_and_clean_exit(self) -> None:
        import stat
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            st_path = worker.write_worker_state("MacStudio.local-48219", pid=48219, version="3.5.0", started_at=1700000000.5, home=home)
            self.assertEqual(st_path, worker.resolve_worker_state_path(home=home))
            self.assertEqual(stat.S_IMODE(os.lstat(st_path).st_mode), 0o600)
            self.assertEqual(worker.read_worker_state(home=home), {"pid": 48219, "worker_id": "MacStudio.local-48219", "version": "3.5.0", "started_at": 1700000000.5})
            # clear_worker_state only removes if PID (and optional worker_id) still match.
            self.assertFalse(worker.clear_worker_state(expected_pid=99999, home=home))
            self.assertFalse(worker.clear_worker_state(expected_pid=48219, expected_worker_id="other-48219", home=home))
            self.assertTrue(worker.clear_worker_state(expected_pid=48219, expected_worker_id="MacStudio.local-48219", home=home))
            self.assertIsNone(worker.read_worker_state(home=home))
            # Refuse unsafe permissions, symlinks, oversize, duplicate keys, and bool PID.
            worker.write_worker_state("MacStudio.local-48219", pid=48219, home=home)
            os.chmod(st_path, 0o644)
            self.assertIsNone(worker.read_worker_state(home=home))
            os.chmod(st_path, 0o600)
            for bad_raw in (b'{"pid":true,"worker_id":"Mac-1"}\n', b'{"pid":1,"pid":2,"worker_id":"Mac-1"}\n', b"x" * (worker.MAX_WORKER_STATE_BYTES + 10)):
                st_path.write_bytes(bad_raw)
                self.assertIsNone(worker.read_worker_state(home=home))
            st_path.write_text(f'{{"pid":48219,"worker_id":"Mac-48219","started_at":{10**400}}}\n', encoding="utf-8")
            self.assertEqual(worker.read_worker_state(home=home)["started_at"], None)
            self.assertRaises(worker.WorkerError, worker.write_worker_state, "Mac-48219", pid=48219, started_at=10**400, home=home)
            # --once worker must never overwrite or delete a running service's worker-state.json.
            env_f, orig_run = home / "w.env", worker.WorkerDaemon.run
            env_f.write_text(f"CODE_MOWER_WORKER_TOKEN={SYNTHETIC_CRED}\n", encoding="utf-8"); os.chmod(env_f, 0o600)  # noqa: E702
            worker.write_worker_state("ServiceHost-48219", pid=48219, home=home)
            try:
                worker.WorkerDaemon.run = lambda self, *, once=False: []  # type: ignore[method-assign]
                with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                    self.assertEqual(worker.run_worker_main(["--control-plane-url", "https://cp.example.com", "--env-file", str(env_f), "--once", "--lanes", "codex"]), 0)
            finally: worker.WorkerDaemon.run = orig_run  # type: ignore[method-assign]  # noqa: E701
            self.assertEqual(worker.read_worker_state(home=home)["worker_id"], "ServiceHost-48219")
            target_file = home / "real.json"
            target_file.write_text('{"pid":48219,"worker_id":"Mac-48219"}\n', encoding="utf-8"); os.chmod(target_file, 0o600)  # noqa: E702
            st_path.unlink(); st_path.symlink_to(target_file)  # noqa: E702
            self.assertIsNone(worker.read_worker_state(home=home))
            self.assertRaises(worker.WorkerError, worker.write_worker_state, "Mac-48219", pid=48219, home=home)
            # Startup fails open when state file is symlinked/unwritable so daemon still runs.
            ran: list[str] = []
            try:
                worker.WorkerDaemon.run = lambda self, *, once=False: (ran.append(self.worker_id) or [])  # type: ignore[method-assign]
                with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                    self.assertEqual(worker.run_worker_main(["--control-plane-url", "https://cp.example.com", "--env-file", str(env_f), "--worker-id", "MacStudio-1", "--lanes", "codex"]), 0)
            finally: worker.WorkerDaemon.run = orig_run  # type: ignore[method-assign]  # noqa: E701
            self.assertEqual(ran, ["MacStudio-1"])

    def test_probe_worker_lane_health_classification_and_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir, tools_dir = root / "bin", root / "tools"
            bin_dir.mkdir()
            tools_dir.mkdir()
            for name in ("codex", "antigravity", "gemini"):
                exe = bin_dir / name
                exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(exe, 0o755)
            non_exec = bin_dir / "claude"
            non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(non_exec, 0o644)
            custom_grok = tools_dir / "grok-bin"
            custom_grok.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(custom_grok, 0o755)
            env = {"PATH": str(bin_dir), "GROK_BUILD_COMMAND": str(custom_grok)}
            result = worker.probe_worker_lane_health(["codex", "claude", "antigravity", "gemini", "grok", "custom_lane", "cursor", "bad/lane"], env=env)
            self.assertEqual(result, {"codex": "healthy", "claude": "unavailable", "antigravity": "healthy", "gemini": "healthy", "grok": "healthy", "custom_lane": "unknown", "cursor": "unknown"})
            self.assertTrue(all(str(root) not in val for val in result.values()))
            # Broken, directory, whitespace-padded, relative, or tilde overrides fail closed (auditors run verbatim under ephemeral HOME/CWD).
            broken = worker.probe_worker_lane_health(["codex", "antigravity", "grok", "gemini", "claude"], env={**env, "CODEX_CLI_PATH": f" {bin_dir / 'codex'} ", "ANTIGRAVITY_CLI_COMMAND": str(bin_dir), "GROK_BUILD_COMMAND": "~/tools/grok-bin", "GEMINI_CLI_COMMAND": "./bin/gemini", "CLAUDE_CLI_PATH": "   "})
            self.assertEqual(broken, {"codex": "unavailable", "antigravity": "unavailable", "grok": "unavailable", "gemini": "unavailable", "claude": "unavailable"})
            # Default antigravity command value still resolves documented alternate binary; relative PATH entries are ignored.
            self.assertEqual(worker.probe_worker_lane_health(["antigravity"], env={**env, "ANTIGRAVITY_CLI_COMMAND": "agy"}), {"antigravity": "healthy"})
            self.assertEqual(worker.probe_worker_lane_health(["codex"], env={"PATH": "."}), {"codex": "unavailable"})
            self.assertEqual(worker.probe_worker_lane_health(["codex"], env={}), {"codex": "unavailable"})
            self.assertRaises(worker.WorkerError, worker.probe_worker_lane_health, "codex")

    def test_claim_and_heartbeat_lane_health_payloads_and_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            codex_exe = bin_dir / "codex"
            codex_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(codex_exe, 0o755)
            remote, sha = _create_remote_bare_repo(root, pr_number=72)
            job = {"lease_token": "lease-lh-1", "repo": "acme/demo", "pr_number": 72, "head_sha": sha, "lane": "codex"}
            script = f"import json, os, pathlib, time; time.sleep(0.25); pathlib.Path(os.environ['CODE_MOWER_WORKER_VERDICT_PATH']).write_text(json.dumps({{'lane_id': 'codex', 'repo': 'acme/demo', 'pr_number': 72, 'head_sha_start': {sha!r}, 'head_sha_end': {sha!r}, 'verdict': 'PASS', 'findings': []}}))"
            with _MockControlPlane(cred=SYNTHETIC_CRED, jobs=[]) as cp:
                client = worker.WorkerControlPlaneClient(cp.url, SYNTHETIC_CRED, allow_insecure_localhost=True)
                # Direct callers omitting lane_health keep exact legacy payload shape; invalid values fail closed.
                self.assertIsNone(client.claim("w-legacy", ["codex"], version="3.8.0", host="h", active_jobs=0, wait_seconds=0))
                self.assertEqual(client.heartbeat("lease-0", "w-legacy", version="3.8.0", host="h", active_jobs=0)["ok"], True)
                self.assertRaises(worker.WorkerError, client.claim, "w-bad", ["codex"], version="3.8.0", host="h", active_jobs=0, lane_health={"codex": "bogus"})
                cp.jobs.append(job)
                wenv = {worker.WORKER_TOKEN_ENV_KEY: SYNTHETIC_CRED, "CODEX_CLI_PATH": str(codex_exe), "CLAUDE_CLI_PATH": str(root / "missing-claude")}
                daemon = worker.WorkerDaemon(client=client, mirror_manager=worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri()), worker_id="w-lh", lanes=["codex", "claude"], worker_env=wenv, concurrency=1, wait_seconds=1, heartbeat_interval_seconds=0.05, command_builder=lambda _l, **_kw: [sys.executable, "-P", "-c", script], source_home=root / "empty-home")
                results = daemon.run(once=True)
                self.assertEqual([(r.status, r.verdict) for r in results], [("completed", "pass")])
                claims = [b for p, b in cp.requests if p == "/worker/claim"]
                hbs = [b for p, b in cp.requests if p == "/worker/heartbeat"]
                self.assertNotIn("lane_health", claims[0])
                self.assertNotIn("lane_health", hbs[0])
                self.assertEqual(claims[1]["lane_health"], {"codex": "healthy", "claude": "unavailable"})
                self.assertTrue(len(hbs) >= 2 and all(b["lane_health"] == {"codex": "healthy", "claude": "unavailable"} for b in hbs[1:]))
                # Single-job run_job without allowed_lanes omits lane_health on heartbeats so other worker lanes are not overwritten.
                hb_before = len(hbs)
                single_res = worker.run_job({**job, "lease_token": "lease-lh-2"}, client=client, mirror_manager=worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri()), worker_id="w-lh", worker_env=wenv, heartbeat_interval_seconds=0.05, command_builder=lambda _l, **_kw: [sys.executable, "-P", "-c", script], source_home=root / "empty-home")
                self.assertEqual((single_res.status, single_res.verdict), ("completed", "pass"))
                single_hbs = [b for p, b in cp.requests if p == "/worker/heartbeat"][hb_before:]
                self.assertTrue(single_hbs and all("lane_health" not in b for b in single_hbs))
            # Rolling-upgrade fallback: older control plane rejecting lane_health with 400 caches backoff and skips redundant retries.
            with _MockControlPlane(cred=SYNTHETIC_CRED, jobs=[], reject_lane_health_400=True) as old_cp:
                old_client = worker.WorkerControlPlaneClient(old_cp.url, SYNTHETIC_CRED, allow_insecure_localhost=True)
                self.assertIsNone(old_client.claim("w-up", ["codex"], version="3.8.0", host="h", active_jobs=0, wait_seconds=0, lane_health={"codex": "healthy"}))
                self.assertTrue(old_client.heartbeat("l-up", "w-up", version="3.8.0", host="h", active_jobs=1, lanes=["codex"], lane_health={"codex": "healthy"})["ok"])
                self.assertEqual([(p, "lane_health" in b) for p, b in old_cp.requests], [("/worker/claim", True), ("/worker/claim", False), ("/worker/heartbeat", False)])

    def test_deterministic_worker_id_across_restarts_installs_and_explicit_override(self) -> None:
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home_a, home_b = root / "home-a", root / "home-b"
            env_a, env_b = root / "install-a/worker.env", root / "install-b/worker.env"
            for ef in (env_a, env_b):
                ef.parent.mkdir(parents=True, mode=0o700)
                ef.write_text(f"CODE_MOWER_WORKER_TOKEN={SYNTHETIC_CRED}\n", encoding="utf-8")
                os.chmod(ef, 0o600)
            # Same host+install stays identical across different PIDs; distinct homes/install roots get distinct IDs.
            with mock.patch.object(worker.os, "getpid", return_value=11111):
                wid_pid1 = worker.default_worker_id(host="MacStudio.local", env_file=env_a)
            with mock.patch.object(worker.os, "getpid", return_value=22222):
                wid_pid2 = worker.default_worker_id(host="MacStudio.local", env_file=env_a)
            wid_env_b = worker.default_worker_id(host="MacStudio.local", env_file=env_b)
            wid_home_a = worker.default_worker_id(host="MacStudio.local", home=home_a)
            wid_home_b = worker.default_worker_id(host="MacStudio.local", home=home_b)
            self.assertEqual(wid_pid1, wid_pid2)
            self.assertNotEqual(wid_pid1, wid_env_b)
            self.assertNotEqual(wid_home_a, wid_home_b)
            self.assertTrue(wid_pid1.startswith("MacStudio.local-") and len(wid_pid1.rsplit("-", 1)[1]) == 8)
            for raw_host in ("", "..___..", "_bad..host_", "x" * 150):
                wid_edge = worker.default_worker_id(host=raw_host, install_root=home_a)
                self.assertEqual(worker.validate_worker_id(wid_edge), wid_edge)
            # run_worker_main produces the same default worker_id across restarts (different PIDs) and honors explicit --worker-id.
            seen_wids, orig_run = [], worker.WorkerDaemon.run
            try:
                worker.WorkerDaemon.run = lambda self, *, once=False: (seen_wids.append(self.worker_id) or [])  # type: ignore[method-assign]
                with mock.patch.dict(os.environ, {"HOME": str(home_a)}, clear=False), mock.patch.object(worker.socket, "gethostname", return_value="MacStudio.local"):
                    with mock.patch.object(worker.os, "getpid", return_value=31001):
                        self.assertEqual(worker.run_worker_main(["--control-plane-url", "https://cp.example.com", "--env-file", str(env_a), "--once", "--lanes", "codex"]), 0)
                    with mock.patch.object(worker.os, "getpid", return_value=42002):
                        self.assertEqual(worker.run_worker_main(["--control-plane-url", "https://cp.example.com", "--env-file", str(env_a), "--once", "--lanes", "codex"]), 0)
                    self.assertEqual(worker.run_worker_main(["--control-plane-url", "https://cp.example.com", "--env-file", str(env_b), "--once", "--lanes", "codex"]), 0)
                    self.assertEqual(worker.run_worker_main(["--control-plane-url", "https://cp.example.com", "--env-file", str(env_a), "--worker-id", "explicit-custom-1", "--once", "--lanes", "codex"]), 0)
            finally:
                worker.WorkerDaemon.run = orig_run  # type: ignore[method-assign]
            self.assertEqual(seen_wids, [wid_pid1, wid_pid1, wid_env_b, "explicit-custom-1"])
if __name__ == "__main__": unittest.main()  # noqa: E701
