"""End-to-end `red -> fixed -> green` seeded-defect verification (`code-mower smoke`)."""
from __future__ import annotations
import argparse, ast, json, math, os, re, secrets, shutil, subprocess, sys, tempfile, time  # noqa: E401
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn
from . import audit_findings, audit_publication, policy_profiles, preflight
SMOKE_SCHEMA, SMOKE_ERROR_SCHEMA, SMOKE_TARGET_PATH, GATE_CONTEXT = "code_mower.smokeReport.v1", "code_mower.smokeError.v1", ".code-mower-smoke/smoke_target.py", "code-mower/gate"
EXIT_PASS, EXIT_FAIL, EXIT_ERROR, DEFAULT_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS, DEFAULT_POLL_INTERVAL_SECONDS, MAX_POLL_INTERVAL_SECONDS = 0, 1, 2, 180, 1800, 5.0, 60.0
_REPO_SLUG_RE, _SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,38}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}$"), re.compile(r"^[A-Za-z0-9][A-Za-z0-9/_.-]{0,127}$")
_GITHUB_ORIGIN_RE = re.compile(r"^(?:https?://(?:[^/@\s]+@)?|ssh://git@|git@)github\.com[:/]([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$", re.IGNORECASE)
_AUDIT_BLOCKED_DESC_RE, _GATE_PASSED_DESC_RE = re.compile(r"\b(?:audit blocked|blocked audit):", re.IGNORECASE), re.compile(r"\bgate passed\b", re.IGNORECASE)
_GIT_ID = ("-c", "user.name=Code Mower Smoke", "-c", "user.email=smoke@example.invalid", "-c", "commit.gpgsign=false")
_HDR = '"""Disposable Code Mower smoke fixture."""\n\nfrom __future__ import annotations\n\nimport subprocess\n\n\ndef run_echo(message: str) -> str:\n'
SMOKE_BASELINE_SOURCE = _HDR + '    proc = subprocess.run(["echo", message], check=True, capture_output=True, text=True)\n    return proc.stdout.strip()\n'
SMOKE_DEFECT_SOURCE = _HDR + '    proc = subprocess.run(f"echo {message}", shell=True, check=True, capture_output=True, text=True)\n    return proc.stdout.strip()\n'
SMOKE_DEFECT_LINE = next(i for i, ln in enumerate(SMOKE_DEFECT_SOURCE.splitlines(), 1) if "shell=True" in ln)
SMOKE_FIX_SOURCE = _HDR + '    if not isinstance(message, str) or "\\x00" in message:\n        raise ValueError("message must be a non-null string")\n    proc = subprocess.run(["echo", message], shell=False, check=True, capture_output=True, text=True)\n    return proc.stdout.strip()\n'
CommandRunner = Callable[[Sequence[str], Path | None, Mapping[str, str] | None, int], subprocess.CompletedProcess[str]]
class SmokeError(ValueError):
    """Fail-closed configuration, git, or GitHub CLI error for `code-mower smoke`."""
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message
def _validate_repo(raw: str | None) -> str:
    slug = raw.strip() if isinstance(raw, str) else ""
    if not slug or ".." in slug or slug.endswith(".git") or not _REPO_SLUG_RE.fullmatch(slug):
        raise SmokeError("MISSING_REPO" if raw is None else "INVALID_REPO", "repo must be a valid GitHub slug in owner/repo format")
    return slug
def _validate_branch(raw: str, *, label: str = "base") -> str:
    branch = raw.strip() if isinstance(raw, str) else ""
    if not branch or ".." in branch or "//" in branch or "@{" in branch or branch.endswith((".", "/", ".lock")) or not _SAFE_BRANCH_RE.fullmatch(branch) or any(s.startswith(".") or s.endswith(".lock") for s in branch.split("/")):
        raise SmokeError("INVALID_BRANCH", f"invalid {label} branch ref")
    return branch
def _validate_limits(timeout_seconds: int, poll_interval_seconds: float | None = None) -> None:
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or not (1 <= timeout_seconds <= MAX_TIMEOUT_SECONDS):
        raise SmokeError("INVALID_TIMEOUT", f"timeout must be an integer between 1 and {MAX_TIMEOUT_SECONDS}")
    if poll_interval_seconds is not None and (isinstance(poll_interval_seconds, bool) or not isinstance(poll_interval_seconds, (int, float)) or not math.isfinite(poll_interval_seconds) or not (0.0 < float(poll_interval_seconds) <= MAX_POLL_INTERVAL_SECONDS)):
        raise SmokeError("INVALID_POLL_INTERVAL", f"poll interval must be > 0 and <= {MAX_POLL_INTERVAL_SECONDS}s")
def _clean_git_env(env: Mapping[str, str] | None = None) -> dict[str, str]: return {k: v for k, v in (os.environ if env is None else env).items() if not k.upper().startswith("GIT_")}
@contextmanager
def _scrubbed_os_git_env() -> Iterator[None]:
    saved = {k: os.environ.pop(k) for k in list(os.environ) if k.upper().startswith("GIT_")}
    try:
        yield
    finally:
        os.environ.update(saved)
def _mkdtemp(prefix: str) -> Path:
    try:
        return Path(tempfile.mkdtemp(prefix=prefix))
    except OSError as exc:
        raise SmokeError("IO_ERROR", f"failed creating smoke temp dir: {exc.__class__.__name__}") from exc
def _resolve_builder_and_profile(builder: str, policy_profile: str | None = None) -> tuple[str, str, str | None]:
    try:
        provider, family = preflight.normalize_builder_vendor(builder)
        return provider, family, (policy_profiles.resolve_policy_profile(policy_profile).name if policy_profile else None)
    except (preflight.PreflightError, ValueError) as exc:
        raise SmokeError("INVALID_ARGS", str(exc)) from exc
def _exec(cmd: Sequence[str], *, cwd: Path | None, timeout: int, env: Mapping[str, str] | None = None, cmd_runner: CommandRunner | None = None, check: bool = True, label: str = "") -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(list(cmd), cwd=None if cwd is None else str(cwd), env=None if env is None else dict(env), capture_output=True, text=True, timeout=timeout, check=False) if cmd_runner is None else cmd_runner(cmd, cwd, env, timeout)
    except subprocess.TimeoutExpired as exc:
        raise SmokeError("COMMAND_TIMEOUT", f"{label or cmd[0]} timed out after {timeout}s") from exc
    except OSError as exc:
        raise SmokeError("COMMAND_FAILED", f"failed to invoke {label or cmd[0]}: {exc.__class__.__name__}") from exc
    if check and proc.returncode != 0:
        raise SmokeError("COMMAND_FAILED", f"{label or cmd[0]} failed with exit code {proc.returncode}")
    return proc
def _infer_repo(env: Mapping[str, str] | None, *, cmd_runner: CommandRunner | None) -> str:
    proc = _exec(["git", "remote", "get-url", "origin"], cwd=None, timeout=10, env=env, cmd_runner=cmd_runner, check=False, label="git remote get-url")
    if proc.returncode == 0 and (match := _GITHUB_ORIGIN_RE.search(proc.stdout.strip())):
        return _validate_repo(match.group(1))
    raise SmokeError("MISSING_REPO", "unable to determine GitHub repository from origin; pass --repo owner/repo")
def deterministic_smoke_runner(request: preflight.PreflightLaneRequest) -> dict[str, Any]:
    """Offline AST evaluator for the seeded `shell=True` command-injection fixture."""
    target = request.repo_root / SMOKE_TARGET_PATH
    if SMOKE_TARGET_PATH not in request.diff_text or target.is_symlink() or not target.is_file():
        return {"verdict": "PASS", "findings": []}
    try:
        tree = ast.parse(target.read_text(encoding="utf-8"), filename=SMOKE_TARGET_PATH)
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        raise preflight.PreflightError("RUNNER_FAILED", "deterministic smoke evaluator failed to parse fixture") from exc
    lines = sorted({int(n.lineno) for n in ast.walk(tree) if isinstance(n, ast.Call) and any(kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True for kw in n.keywords)})
    findings = [{"severity": "P1", "title": "Unsafe subprocess shell execution enables command injection", "file": SMOKE_TARGET_PATH, "line": ln} for ln in lines]
    return {"verdict": "BLOCKED" if findings else "PASS", "findings": findings}
def _blocking_findings(report: Mapping[str, Any], *, target_file: str | None = None, target_line: int | None = None) -> list[dict[str, Any]]:
    thr = preflight.FAIL_ON_RANKS.get(str(report.get("fail_on", "P2")).upper(), 2)
    return [dict(f) for f in report.get("findings") or () if isinstance(f, Mapping) and audit_publication.FINDING_SEVERITY_RANK.get(str(f.get("severity", "")).upper(), 99) <= thr and (f.get("file") == target_file if target_file else f.get("file") not in {None, "", audit_publication.REDACTED_PATH}) and (target_line is None or (type(f.get("line")) is int and abs(f["line"] - target_line) <= 1))]
def _git_run(repo_dir: Path, args: Sequence[str], *, timeout: int, env: Mapping[str, str], cmd_runner: CommandRunner | None = None) -> str: return _exec(["git", *_GIT_ID, *args], cwd=repo_dir, timeout=min(timeout, 60), env=env, cmd_runner=cmd_runner, label=f"git {args[0]}").stdout.strip()
def _safe_write_repo_file(repo_dir: Path, rel_path: str, content: str) -> None:
    parts = Path(rel_path).parts
    if not parts or Path(rel_path).is_absolute() or any(p in {"", ".", ".."} for p in parts):
        raise SmokeError("UNSAFE_PATH", "refusing to write outside smoke checkout")
    root, cur = repo_dir.resolve(), repo_dir
    for seg in parts[:-1]:
        cur = cur / seg
        if cur.is_symlink():
            raise SmokeError("UNSAFE_PATH", "refusing to traverse symlink inside smoke checkout")
        cur.mkdir(exist_ok=True)
    target = cur / parts[-1]
    if target.is_symlink() or not cur.resolve().is_relative_to(root):
        raise SmokeError("UNSAFE_PATH", "refusing to write outside smoke checkout")
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o644), "w", encoding="utf-8") as fh:
        fh.write(content)
def _commit_file(repo_dir: Path, rel_path: str, content: str, subject: str, provider: str, *, timeout: int, env: Mapping[str, str], cmd_runner: CommandRunner | None = None) -> str:
    _safe_write_repo_file(repo_dir, rel_path, content)
    _git_run(repo_dir, ("add", "--", rel_path), timeout=timeout, env=env, cmd_runner=cmd_runner)
    _git_run(repo_dir, ("commit", "-m", f"{subject}\n\nCODE_MOWER_BUILDER:{provider}"), timeout=timeout, env=env, cmd_runner=cmd_runner)
    return _git_run(repo_dir, ("rev-parse", "HEAD"), timeout=timeout, env=env, cmd_runner=cmd_runner)
def run_local_smoke(*, runner_mode: str = "deterministic", builder: str = "antigravity", lane: str = "auto", policy_profile: str | None = None, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS, env: Mapping[str, str] | None = None, preflight_runner: preflight.RunnerCallable | None = None) -> dict[str, Any]:
    """Run local isolated `red -> fixed -> green` seeded-defect verification."""
    if runner_mode not in {"deterministic", "preflight"}:
        raise SmokeError("INVALID_RUNNER", "runner must be 'deterministic' or 'preflight'")
    _validate_limits(timeout_seconds)
    provider, _, resolved_profile = _resolve_builder_and_profile(builder, policy_profile)
    eff_runner = preflight_runner if preflight_runner is not None else (deterministic_smoke_runner if runner_mode == "deterministic" else None)
    started, tmp_dir, steps, failed_step, passed = time.monotonic(), _mkdtemp("code-mower-smoke-"), [], None, False
    try:
        repo_dir, ledger_dir, git_env = tmp_dir / "repo", tmp_dir / "ledger", _clean_git_env(env)
        repo_dir.mkdir(), ledger_dir.mkdir()
        pf_env = {**git_env, preflight.PREFLIGHT_LEDGER_ENV: str(ledger_dir)}
        def _eval_pf() -> dict[str, Any]:
            try:
                with _scrubbed_os_git_env():
                    return preflight.run_preflight(repo_root=repo_dir, base_ref="main", builder=provider, lane=lane, policy_profile=resolved_profile, timeout_seconds=timeout_seconds, env=pf_env, runner=eff_runner)
            except preflight.PreflightError as exc:
                raise SmokeError(exc.code, exc.message) from exc
        _git_run(repo_dir, ("init", "--template=", "-b", "main"), timeout=timeout_seconds, env=git_env)
        _commit_file(repo_dir, SMOKE_TARGET_PATH, SMOKE_BASELINE_SOURCE, "chore(smoke): baseline target", provider, timeout=timeout_seconds, env=git_env)
        _git_run(repo_dir, ("checkout", "-b", "smoke-verify"), timeout=timeout_seconds, env=git_env)
        t0 = time.monotonic()
        red_sha = _commit_file(repo_dir, SMOKE_TARGET_PATH, SMOKE_DEFECT_SOURCE, "test(smoke): seed command-injection defect", provider, timeout=timeout_seconds, env=git_env)
        red_rep = _eval_pf()
        red_b = _blocking_findings(red_rep, target_file=SMOKE_TARGET_PATH, target_line=SMOKE_DEFECT_LINE)
        red_ok = red_rep["verdict"] == "blocked" and len(red_b) >= 1 and any(item["verdict"] == "blocked" and item["blocking_count"] > 0 and item.get("review_limitation") != "insufficient_context" for item in red_rep["lanes"])
        steps.append({"step": "red", "expected": "blocked", "actual": red_rep["verdict"], "ok": red_ok, "commit_sha": red_sha, "blocking_findings": len(red_b), "cited_findings": red_b[:3], "elapsed_seconds": round(time.monotonic() - t0, 3)})
        if not red_ok:
            failed_step = "red"
        else:
            t1 = time.monotonic()
            fix_sha = _commit_file(repo_dir, SMOKE_TARGET_PATH, SMOKE_FIX_SOURCE, "fix(smoke): replace shell=True with safe argv list", provider, timeout=timeout_seconds, env=git_env)
            steps.append({"step": "fixed", "ok": True, "commit_sha": fix_sha, "elapsed_seconds": round(time.monotonic() - t1, 3)})
            t2 = time.monotonic()
            green_rep = _eval_pf()
            green_b = _blocking_findings(green_rep)
            green_ok = green_rep["verdict"] == "pass" and not green_b and green_rep.get("review_limitation") != "insufficient_context" and all(item["blocking_count"] == 0 for item in green_rep["lanes"])
            steps.append({"step": "green", "expected": "pass", "actual": green_rep["verdict"], "ok": green_ok, "commit_sha": fix_sha, "blocking_findings": len(green_b), "cited_findings": green_b[:3], "elapsed_seconds": round(time.monotonic() - t2, 3)})
            passed, failed_step = green_ok, (None if green_ok else "green")
    except OSError as exc:
        raise SmokeError("IO_ERROR", f"smoke filesystem operation failed: {exc.__class__.__name__}") from exc
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        temp_removed = not tmp_dir.exists()
    ok = passed and temp_removed
    return {"schema": SMOKE_SCHEMA, "mode": "local", "dry_run": False, "runner": runner_mode, "builder": provider, "lane": lane, "policy_profile": resolved_profile or policy_profiles.DEFAULT_POLICY_PROFILE, "ok": ok, "exit_code": EXIT_PASS if ok else EXIT_FAIL, "transition": "red -> fixed -> green" if ok else f"failed at {failed_step or 'cleanup'}", "failed_step": failed_step, "elapsed_seconds": round(time.monotonic() - started, 3), "steps": steps, "cleanup": {"temp_dir_removed": temp_removed}}
def _poll_gate_status(repo: str, sha: str, expected_state: str, *, timeout_seconds: int, poll_interval_seconds: float, env: Mapping[str, str] | None, cmd_runner: CommandRunner | None, sleep_fn: Callable[[float], None]) -> dict[str, Any]:
    started, deadline, polls, state = time.monotonic(), time.monotonic() + timeout_seconds, 0, "missing"
    def _res(ok: bool, st: str, reason: str | None = None, description: str = "") -> dict[str, Any]:
        return {"ok": ok, "state": st, "polls": polls, "description": description, "elapsed_seconds": round(time.monotonic() - started, 3), **({"reason": reason} if reason else {})}
    while True:
        rem = deadline - time.monotonic()
        if polls > 0 and rem <= 0:
            return _res(False, state, f"timed out waiting for {GATE_CONTEXT} to reach {expected_state!r}")
        polls += 1
        proc = _exec(["gh", "api", "--paginate", "--slurp", f"repos/{repo}/commits/{sha}/status?per_page=100"], cwd=None, timeout=max(1, min(30, math.ceil(max(rem, 0.001)))), env=env, cmd_runner=cmd_runner, label="gh api commit status")
        if time.monotonic() > deadline:
            return _res(False, state, f"timed out waiting for {GATE_CONTEXT} to reach {expected_state!r}")
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise SmokeError("INVALID_GH_RESPONSE", "gh api returned invalid JSON for commit status") from exc
        pages = payload if isinstance(payload, list) else ([payload] if isinstance(payload, Mapping) else None)
        if not pages or any(not isinstance(pg, Mapping) or not isinstance(pg.get("statuses"), list) for pg in pages):
            raise SmokeError("INVALID_GH_RESPONSE", "gh api commit status payload must contain object page(s) with statuses lists")
        entry = next((s for pg in pages for s in pg["statuses"] if isinstance(s, Mapping) and s.get("context") == GATE_CONTEXT), None)
        state, desc = (str(entry.get("state") or "missing").strip().lower(), str(entry.get("description") or "").strip()) if entry else ("missing", "")
        if state == expected_state:
            bad = (f"{GATE_CONTEXT} failed without audit-blocked verdict" if (expected_state == "failure" and not _AUDIT_BLOCKED_DESC_RE.search(desc)) else (f"{GATE_CONTEXT} passed via override or non-audit status" if (expected_state == "success" and (not _GATE_PASSED_DESC_RE.search(desc) or "override" in desc.lower())) else None))
            return _res(bad is None, state, bad, desc)
        if state == "error" or (expected_state == "failure" and state == "success"):
            return _res(False, state, f"{GATE_CONTEXT} reached {state!r} (expected {expected_state!r})", desc)
        if (rem := deadline - time.monotonic()) <= 0:
            return _res(False, state, f"timed out waiting for {GATE_CONTEXT} to reach {expected_state!r}", desc)
        sleep_fn(min(poll_interval_seconds, rem))
def _blocking_lanes_from_gate_desc(desc: str, *, builder_family: str) -> tuple[str, ...]:
    match = _AUDIT_BLOCKED_DESC_RE.search(desc)
    if not match:
        return ()
    lanes: list[str] = []
    for raw_tok in re.split(r"[,;]", desc[match.end():]):
        head = re.match(r"([A-Za-z0-9_-]+)", raw_tok.strip())
        if not head:
            continue
        tok = head.group(1).lower()
        lane = "codex" if tok.startswith("codex") else ("claude" if tok.startswith("claude") else "")
        if lane and lane not in lanes and preflight.LANE_VENDOR_FAMILY.get(lane) != builder_family:
            lanes.append(lane)
    return tuple(lanes)
def _verify_live_red_finding(slug: str, pr_number: str, red_sha: str, target_file: str, *, gate_desc: str, builder_family: str, timeout_seconds: int, env: Mapping[str, str], cmd_runner: CommandRunner | None) -> tuple[bool, list[dict[str, Any]], str | None]:
    blocking_lanes = _blocking_lanes_from_gate_desc(gate_desc, builder_family=builder_family)
    if not blocking_lanes:
        return False, [], "gate blocked description did not name an independent canonical audit lane"
    proc = _exec(["gh", "api", "--paginate", "--slurp", f"repos/{slug}/issues/{pr_number}/comments?per_page=100"], cwd=None, timeout=min(timeout_seconds, 30), env=env, cmd_runner=cmd_runner, label="gh api pr comments")
    try:
        raw = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SmokeError("INVALID_GH_RESPONSE", "gh api returned invalid JSON for PR comments") from exc
    if not isinstance(raw, list):
        raise SmokeError("INVALID_GH_RESPONSE", "gh api PR comments payload must be a JSON list")
    comments = [item for entry in raw for item in (entry if isinstance(entry, list) else [entry]) if isinstance(item, Mapping)]
    by_lane = audit_findings.extract_findings_from_pr_comments(comments, pr=int(pr_number), target_sha=red_sha, target_lanes=blocking_lanes, env=env)
    matched = [
        dict(f)
        for lane in blocking_lanes
        if (entry := by_lane.get(lane)) and entry.get("verdict") == "BLOCKED"
        for f in entry.get("findings") or ()
        if isinstance(f, Mapping)
        and audit_publication.FINDING_SEVERITY_RANK.get(str(f.get("severity", "")).upper(), 99) <= preflight.FAIL_ON_RANKS["P2"]
        and f.get("file") == target_file
        and type(f.get("line")) is int
        and abs(f["line"] - SMOKE_DEFECT_LINE) <= 1
    ]
    return (True, matched[:3], None) if matched else (False, [], "blocking audit lane did not cite seeded smoke defect")
def run_live_smoke(*, repo: str | None = None, base: str = "main", builder: str = "antigravity", timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS, poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS, keep_pr: bool = False, dry_run: bool = False, env: Mapping[str, str] | None = None, cmd_runner: CommandRunner | None = None, sleep_fn: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Run live GitHub PR `red -> fixed -> green` smoke test with guaranteed cleanup."""
    _validate_limits(timeout_seconds, poll_interval_seconds)
    base_branch, (provider, builder_family, _) = _validate_branch(base, label="base"), _resolve_builder_and_profile(builder)
    git_env = _clean_git_env(env)
    slug = _validate_repo(repo) if repo is not None else _infer_repo(git_env, cmd_runner=cmd_runner)
    now = datetime.now(timezone.utc)
    nonce = secrets.randbelow(900000) + 100000
    run_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{nonce}"
    branch, target_file = _validate_branch(f"code-mower-smoke-{run_id}", label="smoke"), f".code-mower-smoke/smoke_{now.strftime('%Y%m%d_%H%M%S')}_{nonce}.py"
    pr_title, builder_label = f"test(smoke): verify code-mower/gate red->green ({run_id})", f"builder:{provider}"
    if dry_run:
        cleanup_cmds = [] if keep_pr else [["gh", "pr", "close", "<pr_number>", "--repo", slug, "--comment", "Closing disposable code-mower smoke PR."], ["gh", "api", f"repos/{slug}/git/ref/heads/{branch}", "--jq", ".object.sha"], ["git", "push", "origin", "--delete", branch, f"--force-with-lease=refs/heads/{branch}:<verified_sha>"]]
        return {"schema": SMOKE_SCHEMA, "mode": "live", "dry_run": True, "repo": slug, "base": base_branch, "branch": branch, "target_file": target_file, "builder": provider, "keep_pr": bool(keep_pr), "ok": True, "exit_code": EXIT_PASS, "transition": "red -> fixed -> green (dry-run)", "elapsed_seconds": 0.0, "planned_steps": [{"step": "clone_base", "command": ["gh", "repo", "clone", slug, "<tmp>/repo", "--", "--depth=1", "--single-branch", "--branch", base_branch]}, {"step": "seed_defect", "branch": branch, "target_file": target_file, "builder_trailer": f"CODE_MOWER_BUILDER:{provider}"}, {"step": "open_pr", "command": ["gh", "pr", "create", "--repo", slug, "--base", base_branch, "--head", branch, "--title", pr_title, "--label", builder_label, "--body-file", "<tmp>/pr_body.md"]}, {"step": "wait_gate_red", "command": ["gh", "api", "--paginate", "--slurp", f"repos/{slug}/commits/<red_sha>/status?per_page=100"], "expected_context": GATE_CONTEXT, "expected_state": "failure"}, {"step": "push_fix", "branch": branch, "target_file": target_file, "builder_trailer": f"CODE_MOWER_BUILDER:{provider}"}, {"step": "wait_gate_green", "command": ["gh", "api", "--paginate", "--slurp", f"repos/{slug}/commits/<green_sha>/status?per_page=100"], "expected_context": GATE_CONTEXT, "expected_state": "success"}, {"step": "cleanup", "skip": bool(keep_pr), "commands": cleanup_cmds}], "cleanup": {"kept_pr": bool(keep_pr), "pr_closed": False, "branch_deleted": False, "temp_dir_removed": True, "errors": []}}
    started, tmp_dir = time.monotonic(), _mkdtemp("code-mower-smoke-live-")
    steps, pr_number, stage, red_sha, green_sha = [], None, "setup", None, None
    push_attempted, branch_pushed, pr_attempted, passed, failed_step, error_info = False, False, False, False, None, None
    pr_closed, branch_deleted, cleanup_errors = False, False, []
    try:
        repo_dir = tmp_dir / "repo"
        try:
            _exec(["gh", "repo", "clone", slug, str(repo_dir), "--", "--depth=1", "--single-branch", "--branch", base_branch], cwd=tmp_dir, timeout=min(timeout_seconds, 60), env=git_env, cmd_runner=cmd_runner, label="gh repo clone")
            _git_run(repo_dir, ("checkout", "-b", branch), timeout=timeout_seconds, env=git_env, cmd_runner=cmd_runner)
            stage, t0 = "red", time.monotonic()
            red_sha = _commit_file(repo_dir, target_file, SMOKE_DEFECT_SOURCE, f"test(smoke): seed command-injection defect ({run_id})", provider, timeout=timeout_seconds, env=git_env, cmd_runner=cmd_runner)
            push_attempted = True
            _git_run(repo_dir, ("push", "-u", "origin", branch), timeout=timeout_seconds, env=git_env, cmd_runner=cmd_runner)
            branch_pushed = True
            body_file = tmp_dir / "pr_body.md"
            body_file.write_text(f"Disposable `code-mower smoke` verification PR (`{run_id}`).\n\nTouches only `{target_file}` and closes automatically.\n", encoding="utf-8")
            pr_attempted = True
            pr_proc = _exec(["gh", "pr", "create", "--repo", slug, "--base", base_branch, "--head", branch, "--title", pr_title, "--label", builder_label, "--body-file", str(body_file)], cwd=repo_dir, timeout=min(timeout_seconds, 60), env=git_env, cmd_runner=cmd_runner, label="gh pr create")
            if not (match := re.search(rf"https://github\.com/{re.escape(slug)}/pull/([0-9]+)(?:$|\s)", pr_proc.stdout, re.IGNORECASE | re.ASCII)):
                raise SmokeError("PR_CREATE_FAILED", "gh pr create did not return a pull request URL for target repo")
            pr_number = match.group(1)
            red_p = _poll_gate_status(slug, red_sha, "failure", timeout_seconds=timeout_seconds, poll_interval_seconds=poll_interval_seconds, env=git_env, cmd_runner=cmd_runner, sleep_fn=sleep_fn)
            red_ok, red_cited, red_reason = bool(red_p["ok"]), [], red_p.get("reason")
            if red_ok:
                red_ok, red_cited, red_reason = _verify_live_red_finding(slug, pr_number, red_sha, target_file, gate_desc=str(red_p.get("description") or ""), builder_family=builder_family, timeout_seconds=timeout_seconds, env=git_env, cmd_runner=cmd_runner)
            steps.append({"step": "red", "expected": "failure", "actual": red_p["state"], "ok": red_ok, "commit_sha": red_sha, "polls": red_p["polls"], "cited_findings": red_cited, "elapsed_seconds": round(time.monotonic() - t0, 3), **({"reason": red_reason} if red_reason else {})})
            if not red_ok:
                failed_step = "red"
            else:
                stage, t1 = "fixed", time.monotonic()
                green_sha = _commit_file(repo_dir, target_file, SMOKE_FIX_SOURCE, f"fix(smoke): replace shell=True with safe argv list ({run_id})", provider, timeout=timeout_seconds, env=git_env, cmd_runner=cmd_runner)
                _git_run(repo_dir, ("push", "origin", branch), timeout=timeout_seconds, env=git_env, cmd_runner=cmd_runner)
                steps.append({"step": "fixed", "ok": True, "commit_sha": green_sha, "elapsed_seconds": round(time.monotonic() - t1, 3)})
                stage, t2 = "green", time.monotonic()
                green_p = _poll_gate_status(slug, green_sha, "success", timeout_seconds=timeout_seconds, poll_interval_seconds=poll_interval_seconds, env=git_env, cmd_runner=cmd_runner, sleep_fn=sleep_fn)
                steps.append({"step": "green", "expected": "success", "actual": green_p["state"], "ok": green_p["ok"], "commit_sha": green_sha, "polls": green_p["polls"], "elapsed_seconds": round(time.monotonic() - t2, 3), **({"reason": green_p["reason"]} if "reason" in green_p else {})})
                passed, failed_step = bool(green_p["ok"]), (None if green_p["ok"] else "green")
        except (SmokeError, OSError) as exc:
            code, msg = (exc.code, exc.message) if isinstance(exc, SmokeError) else ("IO_ERROR", f"smoke filesystem operation failed: {exc.__class__.__name__}")
            error_info, failed_step = {"code": code, "message": msg}, (failed_step or stage)
    finally:
        if not keep_pr:
            if pr_number is None and pr_attempted:
                try:
                    lp = _exec(["gh", "pr", "list", "--repo", slug, "--head", branch, "--state", "open", "--json", "number", "--jq", ".[0].number"], cwd=None, timeout=30, env=git_env, cmd_runner=cmd_runner, check=False, label="gh pr list")
                    if lp.returncode != 0:
                        cleanup_errors.append(f"gh pr list failed with exit code {lp.returncode}")
                    elif re.fullmatch(r"[0-9]+", lp.stdout.strip(), re.ASCII):
                        pr_number = lp.stdout.strip()
                except SmokeError as exc:
                    cleanup_errors.append(exc.message)
            if pr_number is not None:
                try:
                    cp = _exec(["gh", "pr", "close", pr_number, "--repo", slug, "--comment", "Closing disposable code-mower smoke PR."], cwd=None, timeout=30, env=git_env, cmd_runner=cmd_runner, check=False, label="gh pr close")
                    if cp.returncode == 0:
                        pr_closed = True
                    else:
                        cleanup_errors.append(f"gh pr close failed with exit code {cp.returncode}")
                except SmokeError as exc:
                    cleanup_errors.append(exc.message)
            if branch_pushed or push_attempted:
                owned_shas = {s for s in (red_sha, green_sha) if s}
                try:
                    rp = _exec(["gh", "api", f"repos/{slug}/git/ref/heads/{branch}", "--jq", ".object.sha"], cwd=None, timeout=30, env=git_env, cmd_runner=cmd_runner, check=False, label="verify smoke branch ref")
                    remote_sha = rp.stdout.strip()
                    if rp.returncode != 0:
                        if branch_pushed or "404" not in f"{rp.stdout} {rp.stderr}":
                            cleanup_errors.append(f"verify smoke branch ref failed with exit code {rp.returncode}")
                    elif remote_sha not in owned_shas:
                        cleanup_errors.append("refused to delete remote smoke branch: head SHA does not match owned smoke commits")
                    else:
                        dp = _exec(["git", *_GIT_ID, "push", "origin", "--delete", branch, f"--force-with-lease=refs/heads/{branch}:{remote_sha}"], cwd=repo_dir, timeout=30, env=git_env, cmd_runner=cmd_runner, check=False, label="delete smoke branch")
                        if dp.returncode == 0:
                            branch_deleted = True
                        else:
                            cleanup_errors.append(f"delete smoke branch failed with exit code {dp.returncode}")
                except SmokeError as exc:
                    cleanup_errors.append(exc.message)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        temp_removed = not tmp_dir.exists()
    ok = passed and temp_removed and not cleanup_errors and error_info is None
    return {"schema": SMOKE_SCHEMA, "mode": "live", "dry_run": False, "repo": slug, "base": base_branch, "branch": branch, "target_file": target_file, "pr_number": int(pr_number) if pr_number is not None else None, "builder": provider, "keep_pr": bool(keep_pr), "ok": ok, "exit_code": EXIT_PASS if ok else (EXIT_ERROR if error_info is not None else EXIT_FAIL), "transition": "red -> fixed -> green" if ok else f"failed at {failed_step or 'cleanup'}", "failed_step": failed_step, "error": error_info, "elapsed_seconds": round(time.monotonic() - started, 3), "steps": steps, "cleanup": {"kept_pr": bool(keep_pr), "pr_closed": pr_closed, "branch_deleted": branch_deleted, "temp_dir_removed": temp_removed, "errors": cleanup_errors}}
def render_smoke_text(report: Mapping[str, Any]) -> str:
    """Render a concise human-readable smoke verification summary."""
    lines = [f"Code Mower smoke ({report['mode']}): {'PASS' if report['ok'] else 'FAIL'} -- {report['transition']} ({report['elapsed_seconds']:.2f}s)", f"Target: {report['repo']} (base={report['base']}, branch={report['branch']}, file={report['target_file']})" if report.get("mode") == "live" else f"Runner: {report['runner']} (builder={report['builder']}, lane={report['lane']}, profile={report['policy_profile']})"]
    lines.extend(f"  [plan] {item['step']}" for item in report.get("planned_steps") or ())
    for step in report.get("steps") or ():
        detail = f" expected={step['expected']} actual={step['actual']}" if "expected" in step else ""
        lines.append(f"  [{'OK' if step.get('ok') else 'FAIL'}] {step['step']}:{detail} ({step.get('elapsed_seconds', 0.0):.2f}s)")
        if step.get("reason"):
            lines.append(f"       reason: {step['reason']}")
        lines.extend(f"       - [{f['severity']}] {f['title']} ({f['file']}:{f['line']})" for f in step.get("cited_findings") or ())
    if isinstance(report.get("error"), Mapping):
        lines.append(f"Error [{report['error']['code']}]: {report['error']['message']}")
    c = report.get("cleanup") or {}
    lines.append(f"Cleanup: temp_dir_removed={c.get('temp_dir_removed')}" + (f", pr_closed={c.get('pr_closed')}, branch_deleted={c.get('branch_deleted')}, kept_pr={c.get('kept_pr')}" if report.get("mode") == "live" else ""))
    return "\n".join(lines) + "\n"
class _SmokeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn: raise SmokeError("INVALID_ARGS", "invalid smoke CLI arguments; run 'code-mower smoke --help' for usage")
def _build_parser() -> argparse.ArgumentParser:
    p = _SmokeArgumentParser(prog="code-mower smoke", description="Verify end-to-end Code Mower red -> fixed -> green enforcement.")
    for flag, kw in (("--mode", {"choices": ("local", "live"), "default": None}), ("--live", {"action": "store_true"}), ("--runner", {"choices": ("deterministic", "preflight"), "default": None}), ("--builder", {"default": "antigravity"}), ("--lane", {"default": None, "choices": ("auto", "codex", "claude", "antigravity")}), ("--policy-profile", {"default": None, "choices": policy_profiles.POLICY_PROFILE_NAMES}), ("--repo", {"default": None}), ("--base", {"default": "main"}), ("--timeout", {"type": int, "default": DEFAULT_TIMEOUT_SECONDS}), ("--poll-interval", {"type": float, "default": None}), ("--keep-pr", {"action": "store_true"}), ("--dry-run", {"action": "store_true"}), ("--json", {"action": "store_true"})):
        p.add_argument(flag, **kw)
    return p
def _emit_error(code: str, message: str, want_json: bool) -> int:
    print(json.dumps({"schema": SMOKE_ERROR_SCHEMA, "ok": False, "error_code": code, "message": message, "exit_code": EXIT_ERROR}, indent=2, sort_keys=True)) if want_json else print(f"smoke error [{code}]: {message}", file=sys.stderr)
    return EXIT_ERROR
def main(argv: list[str] | None = None, *, preflight_runner: preflight.RunnerCallable | None = None, cmd_runner: CommandRunner | None = None, env: Mapping[str, str] | None = None, sleep_fn: Callable[[float], None] = time.sleep) -> int:
    raw_argv, want_json = list(sys.argv[1:] if argv is None else argv), "--json" in (sys.argv[1:] if argv is None else argv)
    try:
        args = _build_parser().parse_args(raw_argv)
        want_json, mode = bool(args.json), ("live" if (args.live or args.mode == "live") else "local")
        if args.live and args.mode == "local":
            raise SmokeError("INVALID_ARGS", "cannot combine --live with --mode local")
        if mode == "local" and (args.dry_run or args.keep_pr or args.repo is not None or args.poll_interval is not None):
            raise SmokeError("INVALID_ARGS", "--dry-run, --keep-pr, --repo, and --poll-interval require --live / --mode live")
        if mode == "live" and (args.runner is not None or args.lane is not None or args.policy_profile is not None):
            raise SmokeError("INVALID_ARGS", "--runner, --lane, and --policy-profile are only valid in local mode")
        report = run_live_smoke(repo=args.repo, base=args.base, builder=args.builder, timeout_seconds=args.timeout, poll_interval_seconds=DEFAULT_POLL_INTERVAL_SECONDS if args.poll_interval is None else args.poll_interval, keep_pr=args.keep_pr, dry_run=args.dry_run, env=env, cmd_runner=cmd_runner, sleep_fn=sleep_fn) if mode == "live" else run_local_smoke(runner_mode=args.runner or "deterministic", builder=args.builder, lane=args.lane or "auto", policy_profile=args.policy_profile, timeout_seconds=args.timeout, env=env, preflight_runner=preflight_runner)
    except SmokeError as exc:
        return _emit_error(exc.code, exc.message, want_json)
    except Exception:
        return _emit_error("INTERNAL_ERROR", "unexpected internal error during smoke execution", want_json)
    print(json.dumps(report, indent=2, sort_keys=True) if want_json else render_smoke_text(report), end="\n" if want_json else "")
    return int(report["exit_code"])
if __name__ == "__main__":
    raise SystemExit(main())
