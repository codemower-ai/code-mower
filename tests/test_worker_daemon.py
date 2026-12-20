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
    def __init__(self, *, cred: str, jobs: list[dict[str, Any]], cancel_fn: Callable[[], bool] | None = None, fail_verdicts_once: bool = False) -> None:
        self.cred, self.jobs, self.cancel_fn, self.fail_verdicts_once, self.requests, self.bad_auth, self._lock = cred, list(jobs), cancel_fn, fail_verdicts_once, [], [], threading.Lock()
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
                        cp.requests.append((self.path, json.loads(raw.decode("utf-8"))))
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
            try:
                worker.WorkerDaemon.run = lambda self, *, once=False: (ran.append(once) or [])  # type: ignore[method-assign]
                self.assertEqual(worker.run_worker_main(["--control-plane-url", "https://cp.example.com", "--env-file", str(env_f), "--lanes", "codex"]), 0)
            finally: worker.WorkerDaemon.run = orig_run  # type: ignore[method-assign]  # noqa: E701
            self.assertEqual(ran, [False])
    def test_private_git_auth_lane_rejection_cancel_retry_and_bounded_results(self) -> None:
        mgr = worker.BareMirrorManager()
        gh_env, local_env = mgr._git_env(github_https=True, github_token=SYNTHETIC_CRED), mgr._git_env(github_https=False, github_token=SYNTHETIC_CRED)
        self.assertEqual((gh_env["GIT_CONFIG_COUNT"], gh_env["GIT_CONFIG_VALUE_0"], gh_env["GIT_CONFIG_VALUE_1"], gh_env["GH_TOKEN"]), ("2", "", "!gh auth git-credential", SYNTHETIC_CRED))
        self.assertTrue("GITHUB_TOKEN" not in gh_env and "GIT_CONFIG_COUNT" not in local_env)
        self.assertEqual((worker.build_auditor_env("codex", home_env={"HOME": "/tmp/h"}, artifact_dir=Path("/tmp/a"), worker_env={"GH_TOKEN": SYNTHETIC_CRED})["GITHUB_TOKEN"], worker.build_auditor_env("codex", home_env={"HOME": "/tmp/h"}, artifact_dir=Path("/tmp/a"), worker_env={}, ambient_env={"GH_TOKEN": SYNTHETIC_CRED})["GITHUB_TOKEN"]), (SYNTHETIC_CRED, SYNTHETIC_CRED))
        with tempfile.TemporaryDirectory() as tmp:
            root, seen_fetch, orig_sub = Path(tmp), [], worker.subprocess.run
            (gh_dir := root / ".config" / "gh").mkdir(parents=True)
            self.assertEqual(worker.build_auditor_env("codex", home_env={"HOME": "/tmp/h"}, artifact_dir=root, worker_env={}, ambient_env={}, source_home=root)["GH_CONFIG_DIR"], str(gh_dir))
            fake_pw = type("_PW", (), {"run_git": staticmethod(lambda _rp, a, **_k: subprocess.CompletedProcess(a, 0, "https://github.com/acme/private.git\n" if a[:2] == ["remote", "get-url"] else "ok\n", ""))})()
            try:
                worker.subprocess.run = lambda cmd, **kw: seen_fetch.append((cmd, kw["env"])) or subprocess.CompletedProcess(cmd, 0, "", "")  # type: ignore[assignment]
                with worker._authenticated_pr_worktree_git(fake_pw, root, token=SYNTHETIC_CRED, gh_config_dir=str(gh_dir)):
                    fake_pw.run_git(root, ["fetch", "origin", "main"])
                    fake_pw.run_git(root, ["rev-parse", "HEAD"])
            finally: worker.subprocess.run = orig_sub  # type: ignore[assignment]  # noqa: E701
            self.assertEqual((len(seen_fetch), seen_fetch[0][1]["GIT_CONFIG_VALUE_1"], seen_fetch[0][1]["GH_TOKEN"]), (1, "!gh auth git-credential", SYNTHETIC_CRED))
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
if __name__ == "__main__": unittest.main()  # noqa: E701
