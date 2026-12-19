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
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from code_mower import worker
from code_mower.github_app.webhook import verify_webhook_signature

SYNTHETIC_CRED = "cmw-unit-cred-01234"

def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()

def _create_remote_bare_repo(root: Path, *, pr_number: int = 42) -> tuple[Path, str]:
    remote, work = root / "remote.git", root / "seed"
    for d in (remote, work):
        d.mkdir(parents=True)
    _git(remote, "init", "--bare")
    _git(work, "init")
    (work / "hello.txt").write_text("hello worker\n", encoding="utf-8")
    for args in (("add", "hello.txt"), ("commit", "-m", "initial commit"), ("remote", "add", "origin", remote.as_uri()), ("push", "origin", "HEAD:refs/heads/main", f"HEAD:refs/pull/{pr_number}/head")):
        _git(work, *args)
    return remote, _git(work, "rev-parse", "HEAD")
class _MockControlPlane:
    def __init__(self, *, cred: str, jobs: list[dict[str, Any]], cancel_fn: Callable[[], bool] | None = None, fail_verdicts_once: bool = False) -> None:
        self.cred, self.jobs, self.cancel_fn, self.fail_verdicts_once, self.requests, self.bad_auth, self._lock = cred, list(jobs), cancel_fn, fail_verdicts_once, [], [], threading.Lock()
        cp = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                ok = self.headers.get("Authorization") == f"Bearer {cp.cred}" and verify_webhook_signature(raw, self.headers.get(worker.SIGNATURE_HEADER), cp.cred)
                with cp._lock:
                    if not ok:
                        cp.bad_auth.append(self.path)
                        status, out = 401, b""
                    elif self.path == "/audit-verdicts" and cp.fail_verdicts_once:
                        cp.fail_verdicts_once, status, out = False, 503, b""
                    else:
                        cp.requests.append((self.path, json.loads(raw.decode("utf-8"))))
                        resp = {"job": cp.jobs.pop(0) if cp.jobs else None} if self.path == "/worker/claim" else ({"ok": True, "cancelled": bool(cp.cancel_fn and cp.cancel_fn())} if self.path == "/worker/heartbeat" else ({"ok": True} if self.path == "/audit-verdicts" else None))
                        status, out = (404, b"") if resp is None else (200, json.dumps(resp).encode("utf-8"))
                self.send_response(status)
                if out:
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                if out:
                    self.wfile.write(out)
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
            os.chmod(env_file, 0o644)
            (link := root / "link.env").symlink_to(env_file)
            (bad := root / "bad.env").write_bytes(b"CODE_MOWER_WORKER_TOKEN=abc\r\n")
            os.chmod(bad, 0o600)
            for path, pat in ((env_file, "unsafe owner/mode"), (link, "symlink"), (bad, "NUL or CR")):
                with self.assertRaisesRegex(worker.WorkerError, pat):
                    worker.load_worker_env(path, env={})
    def test_validation_argv_and_strict_artifact_binding(self) -> None:
        for bad_url, allow_local in (("http://example.com", False), ("http://127.0.0.1:8080", False), ("https://user:pw@example.com", False)):
            with self.assertRaises(worker.WorkerError):
                worker.WorkerControlPlaneClient(bad_url, SYNTHETIC_CRED, allow_insecure_localhost=allow_local)
        for bad in ("../etc", "owner/..", "-bad/repo", "owner/-bad", "a/b/c"):
            with self.assertRaises(worker.WorkerError):
                worker.validate_repo_slug(bad)
        wt, art, sha = Path("/tmp/wt"), Path("/tmp/art"), "a" * 40
        for lane in ("codex", "claude", "antigravity"):
            self.assertEqual(worker.build_auditor_argv(lane, repo="acme/demo", pr_number=7, head_sha=sha, worktree_path=wt, artifact_dir=art)[1:6], ["-P", "-m", "code_mower.worker", "--exec-lane", lane])
        self.assertEqual(worker._sanitize_summary("clean pass 🚀", lane="codex", verdict="pass", findings_count=0), "clean pass")
        with tempfile.TemporaryDirectory() as tmp:
            adir = Path(tmp)
            for body, err_pat, ln in (({"verdict": "PASS"}, "invalid_verdict_artifact", "codex"), ({"repo": "acme/demo", "pr_number": 7, "head_sha": sha, "verdict": "PASS", "diff_truncated": True}, "inconclusive_verdict", "antigravity")):
                (adir / "verdict.json").write_text(json.dumps(body), encoding="utf-8")
                with self.assertRaisesRegex(worker.WorkerError, err_pat):
                    worker._parse_verdict_artifact(adir, repo="acme/demo", pr_number=7, head_sha=sha, lane=ln)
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
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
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
            env_f.write_text(f"CODE_MOWER_WORKER_TOKEN={SYNTHETIC_CRED}\n", encoding="utf-8")
            os.chmod(env_f, 0o600)
            try:
                worker.WorkerDaemon.run = lambda self, *, once=False: (ran.append(once) or [])  # type: ignore[method-assign]
                self.assertEqual(worker.run_worker_main(["--control-plane-url", "https://cp.example.com", "--env-file", str(env_f), "--lanes", "codex"]), 0)
            finally:
                worker.WorkerDaemon.run = orig_run  # type: ignore[method-assign]
            self.assertEqual(ran, [False])
if __name__ == "__main__":
    unittest.main()
