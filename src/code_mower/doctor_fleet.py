"""Deterministic fleet consistency audit for `code-mower doctor --fleet` (#1159)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib import error as url_error, parse as url_parse, request as url_request
import argparse
import base64
import http.client
import json
import math
import os
import re
import shlex
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import yaml

from . import __version__, agent_setup, agent_sync_rules, config as cm_config, onboarding_v2, policy_spec, runners, self_update, upgrade, worker, worker_service
from .doctor_checks import detect_repo_slug
from .doctor_checks.github_api import _sanitized_http_status
from .doctor_checks.github_branch import DEFAULT_GATE_STATUS_CONTEXT, GITHUB_ACTIONS_APP_ID
from .doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_SKIP, STATUS_WARN, DoctorCheck
from .github_app.profiles import PROFILES as CLOUD_GATE_PROFILES
from .self_update import _parse_version, validate_version

SCHEMA_VERSION, UPSTREAM_REPO = "code_mower.doctor_fleet.v1", "codemower-ai/code-mower"
FLEET_UPGRADE_SCHEMA = "code_mower.fleet_upgrade.v1"
FLEET_UPGRADE_WORKFLOWS = (".github/workflows/code-mower.yml", ".github/workflows/code-mower-gate.yml", ".github/workflows/code-mower-pr-ops.yml")
CREDENTIAL_SECRET_NAMES = ("CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY", "DISPATCH_TOKEN")
LABELER_WORKFLOW_NAMES = frozenset({"code-mower-agent-pr-labeler.yml", "code-mower-agent-pr-labeler.yaml"})
CREDENTIAL_WORKFLOW_NAMES = LABELER_WORKFLOW_NAMES | frozenset({"code-mower.yml", "code-mower.yaml", "code-mower-gate.yml", "code-mower-gate.yaml", "code-mower-pr-ops.yml", "code-mower-pr-ops.yaml", "code-mower-gate-health.yml", "code-mower-gate-health.yaml", "local-audit-request.yml", "local-audit-request.yaml", "local-cli-audit.yml", "local-cli-audit.yaml"})
_THIN_USES_PATH_RE = re.compile(r"^codemower-ai/code-mower/\.github/workflows/[A-Za-z0-9._-]+\.ya?ml\Z", re.IGNORECASE)
_IMMUTABLE_RUNTIME_REF_RE = re.compile(r"^(?:[0-9a-f]{40}|v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))\Z")
_DIRECT_SECRET_EXPR_RE = re.compile(r"^\$\{\{\s*secrets\.[A-Za-z_][A-Za-z0-9_]*\s*\}\}\Z", re.IGNORECASE)
_LABELER_APP_ID_RE = re.compile(r"\$\{\{[^}]*\bsecrets\.CODE_MOWER_APP_ID\b[^}]*\}\}", re.IGNORECASE | re.DOTALL)
_LABELER_APP_KEY_RE = re.compile(r"\$\{\{[^}]*\bsecrets\.CODE_MOWER_APP_PRIVATE_KEY\b[^}]*\}\}", re.IGNORECASE | re.DOTALL)
DEFAULT_TIMEOUT, MAX_TIMEOUT, MAX_CONFIG_BYTES, MAX_HTTP_BYTES, MAX_FILE_BYTES, MAX_API_PAGES, MAX_COMPARE_CHECKS, MAX_WORKFLOW_FILES = 15.0, 60.0, 128 * 1024, 512 * 1024, 512 * 1024, 5, 20, 25
CONSISTENT_REPO_VARS, RETIRED_REPO_VARS = ("CODE_MOWER_DECISION_AUTHORITIES", "CODE_MOWER_OWNER_LOGIN"), ("CODE_MOWER_CANDIDATE_RUN_ID",)
STANDALONE_PIN_PATH, RELEASE_FACTS_CANDIDATES = "tools/code_mower_standalone_pin.env", ("release-facts.json", "src/data/release-facts.json", "data/release-facts.json", "public/release-facts.json", "src/lib/release-facts.generated.js")
MAX_BRANCH_PR_LOOKUPS, CLOSED_PR_LOOKUP_PER_PAGE = MAX_COMPARE_CHECKS, 10
_JS_TRACKED_KEYS = frozenset({"CODE_MOWER_CLIENT_VERSION", "CODE_MOWER_CLIENT_RELEASE_TAG", "CODE_MOWER_CLIENT_PACKAGE_SPEC"})
_JS_PKG_SPEC_RE = re.compile(r"^[ \t]*code[-_]mower(?:\[[ \t]*[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?:[ \t]*,[ \t]*[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)*[ \t]*\])?[ \t]*==[ \t]*(\S+)[ \t]*\Z", re.IGNORECASE)
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}\Z")
_WORKFLOW_USES_RE = re.compile(r"""(?m)(?:^\s*(?:-\s+)?|[{,]\s*)['"]?uses['"]?\s*:\s*(?P<q>['"]?)(?i:codemower-ai/code-mower)/\.github/workflows/[A-Za-z0-9._-]+\.ya?ml@(?P<ref>[^\s'"#,}]+)(?P=q)[ \t]*(?:#[ \t]*(?P<comment>\S+)(?:[ \t].*)?)?""")
_RUNTIME_REF_RE = re.compile(r"""(?m)(?:^\s*|[{,]\s*)['"]?runtime_ref['"]?\s*:\s*(?P<q>['"]?)(?P<ref>[^\s'"#,}]+)(?P=q)[ \t]*(?:#[ \t]*(?P<comment>\S+)(?:[ \t].*)?)?""")
_STANDALONE_REF_RE = re.compile(r"""(?m)^\s*(?:export[ \t]+)?CODE_MOWER_STANDALONE_REF\s*[:=]\s*(?P<q>['"]?)(?P<ref>[^\s'"#]+)(?P=q)[ \t]*(?:#.*)?$""")
_STANDALONE_URL_RE = re.compile(r"""(?m)^\s*(?:export[ \t]+)?CODE_MOWER_STANDALONE_REPO_URL\s*[:=]\s*(?P<q>['"]?)(?P<url>[^\s'"#]+)(?P=q)[ \t]*(?:#.*)?$""")
_STANDALONE_OVR_KEYS = ("CODE_MOWER_STANDALONE_COMMAND", "CODE_MOWER_STANDALONE_PATH", "CODE_MOWER_STANDALONE_SOURCE_DIR")
_STANDALONE_OVR_RE = re.compile(r"""(?m)^\s*(?:export[ \t]+)?CODE_MOWER_STANDALONE_(?:COMMAND|PATH|SOURCE_DIR)\s*=\s*(?:'[^'\r\n]*\S[^'\r\n]*'|"[^"\r\n]*\S[^"\r\n]*"|[^\s'"#]+)[ \t]*(?:#.*)?$""")
_REQ_RUNTIME_REUSABLES = frozenset({"codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml", "codemower-ai/code-mower/.github/workflows/code-mower-pr-ops-reusable.yml"})
_UPSTREAM_URLS = frozenset({"https://github.com/codemower-ai/code-mower", "https://github.com/codemower-ai/code-mower.git", "git@github.com:codemower-ai/code-mower.git", "git@github.com:codemower-ai/code-mower"})
_PYPROJECT_NAME_RE, _PYPROJECT_VER_RE = re.compile(r"""(?m)^\s*name\s*=\s*["']code-mower["']"""), re.compile(r"""(?m)^\s*version\s*=\s*["']([^"']+)["']""")
_LOOPBACK_HOSTS, CLOUD_GATE_HEALTH_SCHEMA = frozenset({"localhost", "127.0.0.1", "::1"}), "code_mower.githubAppHealth.v1"
DEFAULT_GATE_APP_SLUG = "code-mower-gate"
_APP_SLUG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?\Z", re.ASCII)
_PERM_RANK = {"read": 1, "write": 2, "admin": 3}
_GATE_SCOPE_ORDER = ("issues", "statuses", "pull_requests", "checks", "metadata")
CLAUDE_OAUTH_EXPIRY_ENV = "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT"
CLAUDE_OAUTH_WARN_DAYS = 30
_MIN_UTC_OFFSET, _MAX_UTC_OFFSET = timedelta(hours=-12), timedelta(hours=14)
_EPOCH_MS_RE = re.compile(r"^[1-9][0-9]{12}\Z", re.ASCII)
_EPOCH_S_RE = re.compile(r"^[1-9][0-9]{9}\Z", re.ASCII)
_ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z", re.ASCII)
_ISO_DATETIME_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:[Zz]|[+-](?:0[0-9]|1[0-4]):[0-5][0-9])\Z", re.ASCII)
GhApiFn, HttpProbeFn, RulesCheckFn, RunnerStatusFn, PruneBranchFn = Callable[..., tuple[Any | None, int | None, str | None]], Callable[[str, float], tuple[int | None, str, str | None]], Callable[[], tuple[Mapping[str, Any], int]], Callable[[str, str, float], Mapping[str, Any]], Callable[[str, str, str, float, str], str | None]
WorkerProbeFn = Callable[[str | None, float], Mapping[str, Any]]

@dataclass(frozen=True)
class FleetReport:
    target_version: str
    target_sha: str | None
    repos: tuple[str, ...]
    checks: tuple[DoctorCheck, ...]
    elapsed_ms: int
    failures, warnings, passed, skipped = property(lambda self: sum(c.status == STATUS_FAIL for c in self.checks)), property(lambda self: sum(c.status == STATUS_WARN for c in self.checks)), property(lambda self: sum(c.status == STATUS_PASS for c in self.checks)), property(lambda self: sum(c.status == STATUS_SKIP for c in self.checks))
    status = property(lambda self: STATUS_FAIL if self.failures else (STATUS_WARN if self.warnings else STATUS_PASS))
    def as_dict(self) -> dict[str, Any]:
        return {"schema_version": SCHEMA_VERSION, "mode": "doctor-fleet", "status": self.status, "target_version": self.target_version, "target_sha": self.target_sha, "repos": list(self.repos), "elapsed_ms": self.elapsed_ms, "summary": {"checks": len(self.checks), "passed": self.passed, "warnings": self.warnings, "failures": self.failures, "skipped": self.skipped}, "checks": [c.as_dict() for c in self.checks]}

def _json_or_none(text: str) -> Any:
    with suppress(ValueError, TypeError, RecursionError): return json.loads(text)  # noqa: E701
def _norm_ver(raw: str | None) -> str | None:
    if isinstance(raw, str) and (cleaned := raw.strip().lstrip("vV")):
        with suppress(ValueError): return validate_version(cleaned)  # noqa: E701
    return None
def _vers_equal(left: str, right: str) -> bool:
    with suppress(ValueError): return _parse_version(left) == _parse_version(right)  # noqa: E701
    return left == right
def _safe_ref(name: str) -> bool:
    return bool(name) and len(name) <= 255 and not name.startswith("/") and not name.endswith("/") and ".." not in name and "//" not in name and "@{" not in name and not any(c in ":~^?*[\\" or c.isspace() or ord(c) < 32 for c in name)
def _validate_cloud_gate_url(raw: str) -> str:
    text, parts = (t := raw.strip().rstrip("/")), url_parse.urlsplit(t)
    if parts.username or parts.password or not text or any(c.isspace() or ord(c) < 32 for c in text) or parts.query or parts.fragment or not (host := (parts.hostname or "").lower()) or not (parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK_HOSTS)):
        raise ValueError("--cloud-gate-url must not contain embedded credentials" if (parts.username or parts.password) else "--cloud-gate-url must be a clean https:// (or http://localhost) base URL")
    return text
def _validate_app_slug(raw: str) -> str:
    if not isinstance(raw, str) or not _APP_SLUG_RE.fullmatch(slug := raw.strip()):
        raise ValueError("--gate-app-slug must be a valid GitHub App slug (alphanumeric and hyphens)")
    return slug
def _default_config_dir(*, env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    eff = os.environ if env is None else env
    if r := str(eff.get("CODE_MOWER_CONFIG_DIR") or "").strip(): return Path(r).expanduser()  # noqa: E701
    if x := str(eff.get("XDG_CONFIG_HOME") or "").strip(): return Path(x).expanduser() / "code-mower"  # noqa: E701
    return (home if home is not None else Path.home()) / ".config" / "code-mower"
def _default_fleet_config_path(*, fleet_config: Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    return fleet_config if fleet_config is not None else _default_config_dir(env=env, home=home) / "fleet.json"
def _load_fleet_config(*, fleet_config: Path | None, env: Mapping[str, str], home: Path | None) -> tuple[dict[str, Any], DoctorCheck | None]:
    path = _default_fleet_config_path(fleet_config=fleet_config, env=env, home=home)
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size > MAX_CONFIG_BYTES:
            return {}, DoctorCheck("fleet.config", STATUS_FAIL, "fleet config must be a regular non-symlink file <= 128KB")
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, (DoctorCheck("fleet.config", STATUS_FAIL, f"fleet config not found: {path.name}") if fleet_config is not None else None)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        return {}, DoctorCheck("fleet.config", STATUS_FAIL, f"invalid fleet config: {exc}")
    return (data, None) if isinstance(data, dict) else ({}, DoctorCheck("fleet.config", STATUS_FAIL, "fleet config root must be a JSON object"))
def _parse_repo_list(raw_values: Sequence[str] | str | None) -> list[str]:
    items = [] if raw_values is None else ([raw_values] if isinstance(raw_values, str) else (list(raw_values) if isinstance(raw_values, Sequence) else None))
    if items is None or any(not isinstance(it, str) for it in items): raise ValueError("fleet repos must be owner/repo strings")  # noqa: E701
    seen: dict[str, str] = {}
    return [seen.setdefault(s.lower(), s) for it in items for raw in it.split(",") if raw.strip() and (s := runners.validate_repo(raw.strip())).lower() not in seen]
def _default_gh_api(endpoint: str, *, method: str = "GET", timeout: float = DEFAULT_TIMEOUT, hostname: str = "github.com", env: Mapping[str, str] | None = None, body: Mapping[str, Any] | None = None) -> tuple[Any | None, int | None, str | None]:
    if not (gh_path := shutil.which("gh")): return None, None, "gh CLI not found on PATH"  # noqa: E701
    argv = [gh_path, "api", "--hostname", runners.validate_host(hostname), *(["-X", method] if method != "GET" else ()), endpoint, *(["--input", "-"] if body is not None else ())]
    try:
        proc = subprocess.run(argv, shell=False, capture_output=True, text=True, check=False, timeout=timeout, input=(json.dumps(body) if body is not None else None), env=dict(env) if env is not None else None)
    except (runners.RunnerError, OSError, subprocess.TimeoutExpired) as exc:
        return None, None, str(exc) if isinstance(exc, runners.RunnerError) else exc.__class__.__name__
    return (None, (st := _sanitized_http_status(proc.stderr or "", proc.stdout or "")), (f"HTTP {st}" if st is not None else f"gh api failed (exit {proc.returncode})")) if proc.returncode != 0 else (({}, (204 if method == "DELETE" else 200), None) if not (proc.stdout or "").strip() else ((parsed, 200, None) if (parsed := _json_or_none(proc.stdout)) is not None else (None, 200, "invalid JSON response")))
def _default_prune_branch(repo: str, branch: str, expected_sha: str, timeout: float, gh_host: str = "github.com", *, env: Mapping[str, str] | None = None) -> str | None:
    if not (git_path := shutil.which("git")) or not (gh_path := shutil.which("gh")) or not _safe_ref(branch) or not _SHA40_RE.fullmatch(expected_sha): return "git and gh CLIs are required for atomic branch pruning" if (not shutil.which("git") or not shutil.which("gh")) else "invalid branch name or expected SHA"  # noqa: E701
    try:
        host = runners.validate_host(gh_host)
        run_env = {**{k: v for k, v in (os.environ if env is None else env).items() if not k.startswith("GIT_")}, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GH_HOST": host}
        with tempfile.TemporaryDirectory(prefix="cm-prune-") as tmp:
            subprocess.run([git_path, "init", "-q", "--template=", tmp], shell=False, capture_output=True, check=True, timeout=timeout, env=run_env)
            proc = subprocess.run([git_path, "-C", tmp, "-c", "credential.helper=", "-c", f"credential.https://{host}.helper=!{shlex.quote(gh_path)} auth git-credential", "push", f"--force-with-lease=refs/heads/{branch}:{expected_sha}", f"https://{host}/{repo}.git", f":refs/heads/{branch}"], shell=False, capture_output=True, text=True, check=False, timeout=timeout, env=run_env)
    except (runners.RunnerError, OSError, subprocess.SubprocessError) as exc:
        return str(exc) if isinstance(exc, runners.RunnerError) else f"atomic branch delete failed: {exc.__class__.__name__}"
    return None if proc.returncode == 0 else ("ref moved after inspection" if "stale info" in (proc.stderr or "").lower() else f"atomic git push delete failed (exit {proc.returncode})")
class _NoRedirect(url_request.HTTPRedirectHandler):
    def redirect_request(self, *_a: Any, **_k: Any) -> None: return None  # noqa: E701
def _default_http_probe(url: str, timeout: float) -> tuple[int | None, str, str | None]:
    req, opener = url_request.Request(url, headers={"Accept": "application/json", "User-Agent": f"code-mower/{__version__}"}), url_request.build_opener(_NoRedirect(), url_request.HTTPSHandler(context=ssl.create_default_context()))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", None) or resp.getcode() or 200), resp.read(MAX_HTTP_BYTES).decode("utf-8", errors="replace"), None
    except url_error.HTTPError as exc:
        body = ""
        with closing(exc), suppress(OSError, http.client.HTTPException, TimeoutError, ssl.SSLError):
            body = exc.read(MAX_HTTP_BYTES).decode("utf-8", errors="replace")
        return exc.code, body, f"HTTP {exc.code}"
    except (url_error.URLError, http.client.HTTPException, TimeoutError, OSError, ssl.SSLError) as exc:
        return None, "", exc.__class__.__name__
def _default_runner_status(host: str, target_version: str, timeout: float, *, env: Mapping[str, str], home: Path | None) -> Mapping[str, Any]:
    def _bounded_run(argv: Sequence[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        safe_e = {k: v for k, v in (env if kw.get("env") is None else kw["env"]).items() if k != worker.WORKER_TOKEN_ENV_KEY}
        return subprocess.run([f"ConnectTimeout={max(1, min(int(timeout), 10))}" if a.startswith("ConnectTimeout=") else a for a in argv], **{**kw, "env": safe_e, "timeout": timeout})
    try: return runners.run_runners_status(host=(None if host == "local" else host), current_version=target_version, env=env, home=home, run=(_bounded_run if host != "local" else None))  # noqa: E701
    except runners.RunnerError as exc: return {"ok": False, "host": host, "error": str(exc)}  # noqa: E701
def _gh_paginated(gh_api: GhApiFn, endpoint: str, *, timeout: float, item_key: str | None = None, max_pages: int = MAX_API_PAGES, empty_first_page_statuses: tuple[int, ...] = ()) -> tuple[list[Any] | None, bool, str | None]:
    items, sep = [], ("&" if "?" in endpoint else "?")
    for page in range(1, max_pages + 1):
        payload, status, err = gh_api(f"{endpoint}{sep}per_page=100&page={page}", timeout=timeout)
        if page == 1 and any(
            status == code or (status is None and err == f"HTTP {code}")
            for code in empty_first_page_statuses
        ):
            return [], False, None
        batch = payload.get(item_key) if (err is None and item_key and isinstance(payload, Mapping)) else payload
        if err is not None or not isinstance(batch, list): return None, False, err or "unexpected API payload shape"  # noqa: E701
        items.extend(batch)
        if len(batch) < 100: return items, False, None  # noqa: E701
    return items, True, None
def _fetch_file_with_sha(gh_api: GhApiFn, repo: str, path: str, *, timeout: float, ref: str | None = None, strict_utf8: bool = False) -> tuple[str | None, str | None, int | None, str | None]:
    q = f"?ref={url_parse.quote(ref, safe='')}" if ref else ""
    payload, status, err = gh_api(f"repos/{repo}/contents/{url_parse.quote(path, safe='/')}{q}", timeout=timeout)
    if err is not None or isinstance(payload, str): return (payload[:MAX_FILE_BYTES], None, 200, None) if err is None else (None, None, status, err)  # noqa: E701
    if not isinstance(payload, Mapping): return None, None, status, "missing or invalid file content"  # noqa: E701
    if ((ftype := payload.get("type")) is not None and ftype != "file") or payload.get("target") is not None: return None, None, status, f"non-regular file type: {ftype or 'symlink'}"  # noqa: E701
    if not isinstance(raw := payload.get("content"), str): return None, None, status, "missing or invalid file content"  # noqa: E701
    blob_sha = raw_sha.lower() if isinstance(raw_sha := payload.get("sha"), str) and _SHA40_RE.fullmatch(raw_sha) else None
    if payload.get("encoding") != "base64": return raw[:MAX_FILE_BYTES], blob_sha, 200, None  # noqa: E701
    with suppress(ValueError, UnicodeEncodeError):
        decoded = base64.b64decode(raw.encode("ascii"), validate=False)
        if len(decoded) > MAX_FILE_BYTES: return None, blob_sha, status, "file exceeds size limit"  # noqa: E701
        if strict_utf8:
            try: return decoded.decode("utf-8"), blob_sha, 200, None  # noqa: E701
            except UnicodeDecodeError: return None, blob_sha, status, "invalid UTF-8 content"  # noqa: E701
        return decoded.decode("utf-8", errors="replace"), blob_sha, 200, None
    return None, blob_sha, status, "invalid base64 content"
def _fetch_file(gh_api: GhApiFn, repo: str, path: str, *, timeout: float) -> tuple[str | None, int | None, str | None]:
    text, _, status, err = _fetch_file_with_sha(gh_api, repo, path, timeout=timeout)
    return text, status, err
def _resolve_target_release(*, target_version: str | None, offline: bool, timeout: float, gh_api: GhApiFn, pypi_fetcher: Callable[[float], str] | None) -> tuple[str, str | None, DoctorCheck]:
    def _tag_sha(tag: str) -> str | None:
        c, _, _ = gh_api(f"repos/{UPSTREAM_REPO}/commits/refs/tags/{url_parse.quote(tag, safe='')}", timeout=timeout)
        return c["sha"] if isinstance(c, Mapping) and isinstance(c.get("sha"), str) and _SHA40_RE.fullmatch(c["sha"]) else None
    if target_version is not None:
        if not (ver := _norm_ver(target_version)): raise ValueError(f"invalid --target-version: {target_version!r}")  # noqa: E701
        return ver, (sha := None if offline else _tag_sha(f"v{ver}")), DoctorCheck("fleet.release_target", STATUS_PASS if (offline or sha) else STATUS_WARN, f"explicit target v{ver}" + (f" ({sha[:8]})" if sha else ("" if offline else " (release SHA lookup failed)")), detail={"source": "explicit", "target_version": ver, "target_sha": sha})
    if offline: return __version__, None, DoctorCheck("fleet.release_target", STATUS_PASS, f"offline mode using local CLI v{__version__}", detail={"source": "local", "target_version": __version__})  # noqa: E701
    def _get_pypi() -> tuple[str | None, str | None]:
        try: return _norm_ver((pypi_fetcher or (lambda t: self_update.fetch_pypi_version(timeout=t)))(timeout)), None  # noqa: E701
        except Exception as exc: return None, str(exc)  # noqa: BLE001, E701
    def _get_gh() -> tuple[str | None, str | None, str | None]:
        rel, _, err = gh_api(f"repos/{UPSTREAM_REPO}/releases/latest", timeout=timeout)
        return (ver, _tag_sha(tag), None) if (ver := _norm_ver(tag := (str(rel.get("tag_name") or "").strip() if (err is None and isinstance(rel, Mapping)) else ""))) else (None, None, err or f"unrecognized release tag {tag!r}")
    with ThreadPoolExecutor(max_workers=2) as pool:
        (pypi_ver, pypi_err), (gh_ver, gh_sha, gh_err) = [f.result() for f in (pool.submit(_get_pypi), pool.submit(_get_gh))]
    if pypi_ver and gh_ver:
        chosen, aligned = (pypi_ver if _parse_version(pypi_ver) >= _parse_version(gh_ver) else gh_ver), _vers_equal(pypi_ver, gh_ver)
        chosen_sha, ok_all = (gh_sha if (aligned or chosen == gh_ver) else None), (aligned and bool(gh_sha))
        msg = f"PyPI and GitHub Release aligned at v{pypi_ver} ({gh_sha[:8]})" if ok_all else (f"PyPI and GitHub Release aligned at v{pypi_ver}, but release SHA lookup failed" if aligned else f"PyPI (v{pypi_ver}) and GitHub Release (v{gh_ver}) differ; auditing against v{chosen}")
        return chosen, chosen_sha, DoctorCheck("fleet.release_target", STATUS_PASS if ok_all else STATUS_WARN, msg, detail={"pypi_version": pypi_ver, "github_version": gh_ver, "target_sha": chosen_sha})
    ver, src = (pypi_ver or gh_ver or __version__), ("pypi" if pypi_ver else ("github_release" if gh_ver else "local_fallback"))
    return ver, (gh_sha if gh_ver else None), DoctorCheck("fleet.release_target", STATUS_WARN, f"resolved v{ver} from {src} (partial lookup)" if (pypi_ver or gh_ver) else f"offline fallback to local CLI v{__version__}", detail={"source": src, "target_version": ver, "target_sha": gh_sha, "pypi_error": pypi_err, "github_error": gh_err})
_LEGACY_MANAGED_WORKFLOW_NAMES = frozenset({
    *onboarding_v2.ZERO_WORKFLOW_OBSOLETE_WORKFLOWS,
    *onboarding_v2.ZERO_WORKFLOW_LOCAL_CLI_AUDIT_WORKFLOWS,
    "code-mower.yml",
    "cloud-audit-ubuntu.yml",
    "dispatch-lanes.yml",
    "lane-mac-runner.yml",
    "antigravity-shadow-audit.yml",
    "antigravity-cli-clear-stale.yml",
    "devin-clear-stale.yml",
    "devin-audit-bridge.yml",
    "cursor-cloud-agent-audit-bridge.yml",
    "local-llm-audit.yml",
    "builder-lineage-producer.yml",
})
_LEGACY_WORKFLOW_ENV_PREFIXES = (
    "CODE_MOWER_STANDALONE_",
    "CODE_MOWER_LOCAL_AUDIT_",
    "CODE_MOWER_GATE_",
    "CODE_MOWER_AGENT_PR_",
    "CODE_MOWER_FIX_ROUND_",
)
_LEGACY_WORKFLOW_ENV_KEYS = frozenset({
    "CODE_MOWER_EMBEDDED_GATE",
    "CODE_MOWER_PUBLICATION_CONFIG",
    "CODE_MOWER_AUDIT_STAGE_PATH",
    "CODE_MOWER_AUTHOR_EXCLUSION_JSON",
    "CODE_MOWER_BUILDER_LANES_JSON",
    "CODE_MOWER_MAX_WIP",
    "CODE_MOWER_READY_LABEL",
    "CODE_MOWER_OWNER_LABELS_JSON",
    "CODE_MOWER_TRUSTED_AUTHORS_JSON",
    "CODE_MOWER_TRUSTED_AUTHORS_JSON_OVERRIDE",
})
_LEGACY_WORKFLOW_TITLES = frozenset({
    "code mower gate",
    "code mower local cli audits",
    "code mower local audit publication",
    "code mower local audit request",
    "code mower agent pr labeler",
    "code mower fix-round dispatch",
    "code mower claude clear stale audits",
    "code mower codex clear stale audits",
    "code mower clear stale audits",
    "claude audit labeler",
    "codex audit labeler",
    "code mower cloud audits (ubuntu)",
    "code mower audit label cleanup",
    "code mower gate health",
    "code mower pr ops",
    "code mower weekly status",
    "code mower owner notify",
    "antigravity shadow audit",
    "dispatch lanes",
    "mac lane runner",
    "staged lineage attribution",
    "devin audit bridge",
    "cursor cloud agent audit bridge",
})
_HOSTED_BRIDGE_ENV_KEYS = frozenset({"PR_NUMBER", "EXPECTED_HEAD_SHA", "NEEDS_LABEL"})
_LEGACY_RUNNER_LABELS = frozenset({"code-mower-audit", "code-mower-lane"})
_DIRECT_AUDIT_SUBCOMMANDS = frozenset({"codex-audit", "claude-audit", "antigravity-cli", "gemini-cli", "devin-cli-audit", "coderabbit-cli", "grok-build", "hermes-cli", "muse-cli", "gate-health"})
_DIRECT_AUDIT_MODULES = frozenset({"codex_audit_pr", "claude_audit_pr", "antigravity_cli_audit_pr", "gemini_cli_audit_pr", "devin_cli_audit_pr", "coderabbit_cli_audit_pr", "grok_build_audit_pr", "hermes_cli_audit_pr", "muse_cli_audit_pr", "local_llm_audit_pr", "gate_health"})
_LEGACY_AUDIT_SCRIPT_NAMES = frozenset({f"run_{m}.sh" for m in _DIRECT_AUDIT_MODULES} | {f"{m}.py" for m in _DIRECT_AUDIT_MODULES} | {"run_antigravity_audit_pr.sh", "run_code_mower_gate.sh", "antigravity_shadow_helper.py"})
_SHELL_LEAD_KEYWORDS = frozenset({"!", "{", "if", "then", "elif", "else", "do", "while", "until", "time", "exec", "command", "nohup"})
_SHELL_ASSIGN_RE, _STANDALONE_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*="), re.compile(r"^CODE_MOWER_STANDALONE_[A-Z0-9_]*=")
_ARRAY_LHS_RE = re.compile(r"(?:^|[ \t])[A-Za-z_][A-Za-z0-9_]*\+?=\Z")
_ANSIC_ESCAPES = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
_ANSIC_ESC_RE = re.compile(r"""\\(?:([abefnrtv\\'"?E])|x([0-9a-fA-F]{1,2})|u([0-9a-fA-F]{1,4})|U([0-9a-fA-F]{1,8})|([0-7]{1,3})|c(.))""", re.DOTALL)
_STDIN_OVERRIDE_OPS = frozenset({"<", "<<", "<<-", "<&", "<>"})
_REDIR_OPS = ("<<<", "<<-", "&>>", "<<", "<>", "<&", "&>", ">>", ">&", "<", ">")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?\Z")
_INLINE_STANDALONE_ASSIGN_RE = re.compile(r"(?m)(?:^|[;&|])[ \t]*(?:(?:export|env)[ \t]+)?(?:[A-Za-z_][A-Za-z0-9_]*=[^\s;&|]+[ \t]+)*CODE_MOWER_STANDALONE_[A-Z0-9_]*=")
_POLICY_YAML_ERR_MAP = (("anchors and aliases", "YAML anchors/aliases are not allowed"), ("explicit yaml tag", "explicit YAML tags are not allowed"), ("duplicate yaml key", "duplicate YAML mapping key"), ("mapping key must be a scalar", "YAML mapping keys must be strings"), ("exceeds maximum allowed size", "exceeds maximum allowed size"))
_POLICY_SCHEMA_ERR_MAP = (("exceeds maximum allowed size", "exceeds maximum allowed size"), ("top-level document must be a mapping", "top-level document must be a mapping"), ("unknown policy spec key", "unknown policy spec key(s)"), ("unknown blocking key", "unknown blocking key(s)"), ("unknown budgets key", "unknown budgets key(s)"), ("unknown auto_approve key", "unknown auto_approve key(s)"), ("version must be", f"version must be {policy_spec.POLICY_SPEC_VERSION}"), ("blocking.severities", "invalid blocking.severities"), ("blocking.p2_round_limit", "invalid blocking.p2_round_limit"), ("blocking must be", "blocking must be a mapping"), ("lanes", "invalid lanes configuration"), ("gate_publisher", "invalid gate_publisher (expected cloud_app or github_actions)"), ("auto_approve", "invalid auto_approve configuration"), ("protected_paths", "invalid protected_paths"), ("budgets.max_diff_bytes", "invalid budgets.max_diff_bytes"), ("budgets.max_pr_lines", "invalid budgets.max_pr_lines"), ("budgets.max_budget_usd", "invalid budgets.max_budget_usd"), ("budgets", "invalid budgets configuration"), ("preset", "invalid preset (expected solo, team, or regulated)"))


def _is_cm_uses(raw: Any) -> bool:
    return isinstance(raw, str) and raw.strip().lower().startswith(("codemower-ai/code-mower/.github/workflows/", "codemower-ai/code-mower@"))


def _env_has_legacy_cm_key(env_map: Any) -> bool:
    return isinstance(env_map, Mapping) and any(
        isinstance(k, str) and ((norm := k.strip().upper()).startswith(_LEGACY_WORKFLOW_ENV_PREFIXES) or norm in _LEGACY_WORKFLOW_ENV_KEYS)
        for k in env_map
    )


def _label_seq_has_cm_runner(raw: Any) -> bool:
    if isinstance(raw, str):
        return raw.strip().lower() in _LEGACY_RUNNER_LABELS
    if isinstance(raw, list):
        return any(isinstance(v, str) and v.strip().lower() in _LEGACY_RUNNER_LABELS for v in raw)
    return False


def _runs_on_has_cm_label(raw: Any) -> bool:
    if isinstance(raw, Mapping):
        return _label_seq_has_cm_runner(raw.get("labels")) or _label_seq_has_cm_runner(raw.get("group"))
    return _label_seq_has_cm_runner(raw)


def _step_is_hosted_bridge(step: Mapping[str, Any]) -> bool:
    if not (isinstance(sn := step.get("name"), str) and (low := " ".join(sn.split()).lower()).startswith("requeue ") and low.endswith(" hosted review")):
        return False
    env_map = step.get("env")
    return isinstance(env_map, Mapping) and _HOSTED_BRIDGE_ENV_KEYS.issubset({k.strip().upper() for k in env_map if isinstance(k, str)})


def _tok_basename(tok: str) -> str:
    return tok.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()


def _is_direct_audit_cli(args: Sequence[str]) -> bool:
    if not args:
        return False
    sub = args[0].lower()
    return (len(args) >= 2 and args[1].lower() == "audit") if sub == "local-llm" else (sub in _DIRECT_AUDIT_SUBCOMMANDS)


def _decode_ansic_body(body: str) -> str:
    def _rep(m: re.Match[str]) -> str:
        if (s := m.group(1)) is not None:
            return _ANSIC_ESCAPES[s]
        if (o := m.group(5)) is not None:
            return chr(int(o, 8) & 0xFF)
        if (c := m.group(6)) is not None:
            return "\x7f" if c == "?" else chr(ord(c) & 0x1F)
        val = int(m.group(2) or m.group(3) or m.group(4), 16)
        return chr(val) if (val <= 0x10FFFF and not (0xD800 <= val <= 0xDFFF)) else m.group(0)
    return _ANSIC_ESC_RE.sub(_rep, body).split("\x00", 1)[0]


def _scan_segment(seg: str) -> list[tuple[str, str, int]]:
    tokens: list[tuple[str, str, int]] = []
    i, n = 0, len(seg)
    while i < n:
        while i < n and seg[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        if seg[i] in "<>" or (seg[i] == "&" and i + 1 < n and seg[i + 1] == ">"):
            op = next(o for o in _REDIR_OPS if seg.startswith(o, i))
            tokens.append((op, "op", start))
            i += len(op)
            continue
        buf: list[str] = []
        quoted = False
        while i < n and not seg[i].isspace():
            ch = seg[i]
            if ch in "<>" or (ch == "&" and i + 1 < n and seg[i + 1] == ">"):
                break
            if ch == "\\":
                if i + 1 >= n:
                    raise ValueError("trailing escape")
                quoted = True
                buf.append(seg[i + 1])
                i += 2
            elif ch == "$" and i + 1 < n and seg[i + 1] == "'":
                quoted, j = True, i + 2
                while j < n and seg[j] != "'":
                    j += 2 if (seg[j] == "\\" and j + 1 < n) else 1
                if j >= n:
                    raise ValueError("unclosed ANSI-C quote")
                buf.append(_decode_ansic_body(seg[i + 2 : j]))
                i = j + 1
            elif ch == "'":
                quoted = True
                end = seg.find("'", i + 1)
                if end < 0:
                    raise ValueError("unclosed single quote")
                buf.append(seg[i + 1 : end])
                i = end + 1
            elif ch == '"':
                quoted = True
                i += 1
                while i < n and seg[i] != '"':
                    if seg[i] == "\\" and i + 1 < n:
                        nxt = seg[i + 1]
                        buf.append(nxt if nxt in {'"', "\\", "$", "`", "\n"} else "\\" + nxt)
                        i += 2
                    else:
                        buf.append(seg[i])
                        i += 1
                if i >= n:
                    raise ValueError("unclosed double quote")
                i += 1
            else:
                buf.append(ch)
                i += 1
        word = "".join(buf)
        kind = "fd" if (not quoted and word.isascii() and word.isdigit() and i < n and seg[i] in "<>") else "word"
        tokens.append((word, kind, start))
    return tokens


def _parse_fd_num(tok: str | None) -> int | None:
    if tok and tok.isascii() and tok.isdigit() and len(tok) <= 9:
        return int(tok)
    return None


def _fd_path_num(target: str | None) -> int | None:
    if not target:
        return None
    if (std := {"/dev/stdin": 0, "/dev/stdout": 1, "/dev/stderr": 2}.get(target)) is not None:
        return std
    for prefix in ("/dev/fd/", "/proc/self/fd/"):
        if target.startswith(prefix):
            return _parse_fd_num(target[len(prefix) :])
    return None


def _strip_redirections_and_fds(scanned: Sequence[tuple[str, str, int]]) -> tuple[list[str], dict[int, tuple[str, Any]]]:
    words: list[str] = []
    fd_map: dict[int, tuple[str, Any]] = {0: ("pipe", None), 1: ("stdout", None), 2: ("stderr", None)}
    i, n = 0, len(scanned)
    while i < n:
        tok, kind, _ = scanned[i]
        is_fd = kind == "fd" and i + 1 < n and scanned[i + 1][1] == "op"
        if is_fd or kind == "op":
            op_idx = i + 1 if is_fd else i
            op, _, op_pos = scanned[op_idx]
            target = scanned[op_idx + 1][0] if (op_idx + 1 < n and scanned[op_idx + 1][1] != "op") else None
            if op in {"&>", "&>>"} and not is_fd:
                dst = fd_map[src_fd] if ((src_fd := _fd_path_num(target)) is not None and fd_map.get(src_fd) in {("stdout", None), ("stderr", None)}) else ("other", None)
                fd_map[1] = fd_map[2] = dst
            elif (fd := _parse_fd_num(tok) if is_fd else (0 if (op == "<<<" or op in _STDIN_OVERRIDE_OPS) else 1)) is not None:
                if op == "<<<":
                    fd_map[fd] = ("herestring", target)
                elif op in {"<<", "<<-"} and target is not None:
                    fd_map[fd] = ("heredoc", op_pos)
                elif op in {"<&", ">&"} and target is not None:
                    if (src_fd := _parse_fd_num(target)) is not None:
                        fd_map[fd] = fd_map.get(src_fd, ("other", None))
                    elif target.endswith("-") and (src_fd := _parse_fd_num(target[:-1])) is not None:
                        src_val = fd_map.get(src_fd, ("other", None))
                        if src_fd != fd:
                            fd_map[src_fd] = ("other", None)
                        fd_map[fd] = src_val
                    elif not is_fd and op == ">&" and target != "-":
                        dst = fd_map[src_fd] if ((src_fd := _fd_path_num(target)) is not None and fd_map.get(src_fd) in {("stdout", None), ("stderr", None)}) else ("other", None)
                        fd_map[1] = fd_map[2] = dst
                    else:
                        fd_map[fd] = ("other", None)
                elif op in {"<", "<>"} and (src_fd := _fd_path_num(target)) is not None:
                    fd_map[fd] = fd_map.get(src_fd, ("other", None))
                elif op in {">", ">>"} and fd != 0 and (src_fd := _fd_path_num(target)) is not None and fd_map.get(src_fd) in {("stdout", None), ("stderr", None)}:
                    fd_map[fd] = fd_map[src_fd]
                else:
                    fd_map[fd] = ("other", None)
            i = op_idx + (2 if target is not None else 1)
        else:
            words.append(tok)
            i += 1
    return words, fd_map


def _parse_shell_opts_detail(toks: Sequence[str], idx: int) -> tuple[int, bool, bool, bool, bool, bool]:
    base, j, n = _tok_basename(toks[idx]), idx + 1, len(toks)
    saw_c = saw_s = noexec = non_exec = verbose = info_exit = False

    def _apply_named(name: str, enabling: bool) -> None:
        nonlocal noexec, verbose
        norm = name.lower().replace("_", "")
        if base == "zsh":
            norm = norm.replace("-", "")
            if norm == "exec": noexec = not enabling; return  # noqa: E701, E702
            if norm == "noverbose": verbose = not enabling; return  # noqa: E701, E702
        if norm == "noexec": noexec = enabling  # noqa: E701
        elif norm == "verbose": verbose = enabling  # noqa: E701

    while j < n and toks[j].startswith(("-", "+")):
        opt = toks[j]
        if opt in {"--", "-"}:
            return j + 1, saw_c, saw_s, noexec or non_exec, verbose, info_exit
        if opt.startswith("--"):
            if base in {"bash", "zsh"} and opt in {"--version", "--help"}:
                non_exec = info_exit = True
            elif base == "bash" and opt in {"--dump-strings", "--dump-po-strings"}:
                non_exec = True
            elif base == "zsh" or (base == "bash" and opt in {"--noexec", "--verbose"}):
                _apply_named(opt[2:], True)
            j += 2 if (base == "bash" and opt in {"--rcfile", "--init-file"}) else 1
            continue
        enabling, arg_pos = opt.startswith("-"), j + 1
        for k, c in enumerate(opt[1:]):
            if enabling and c == "c": saw_c = True  # noqa: E701
            elif enabling and c == "s": saw_s = True  # noqa: E701
            elif c == "n": noexec = enabling  # noqa: E701
            elif c == "v": verbose = enabling  # noqa: E701
            elif enabling and c == "D" and base == "bash": non_exec = True  # noqa: E701
            elif c == "o":
                if base == "zsh" and (rest := opt[k + 2 :]):
                    _apply_named(rest, enabling)
                    break
                if arg_pos < n:
                    _apply_named(toks[arg_pos], enabling)
                arg_pos += 1
            elif c == "O" and base == "bash":
                arg_pos += 1
        j = arg_pos
    return j, saw_c, saw_s, noexec or non_exec, verbose, info_exit


def _parse_shell_opts(toks: Sequence[str], idx: int) -> tuple[int, bool, bool, bool]:
    j, saw_c, saw_s, noexec, _, _ = _parse_shell_opts_detail(toks, idx)
    return j, saw_c, saw_s, noexec


def _shell_input_fd(toks: Sequence[str]) -> int | None:
    idx, _ = _skip_shell_prefixes(toks)
    if idx >= len(toks) or _tok_basename(toks[idx]) not in {"sh", "bash", "zsh", "dash"}:
        return None
    j, saw_c, saw_s, noexec = _parse_shell_opts(toks, idx)
    if saw_c or noexec:
        return None
    if saw_s or j >= len(toks):
        return 0
    return _fd_path_num(toks[j])


def _pipe_propagated_sources(words: Sequence[str], fd_map: Mapping[int, tuple[str, Any]]) -> list[tuple[str, Any]]:
    idx, _ = _skip_shell_prefixes(words)
    stdout_to_pipe = fd_map.get(1) == ("stdout", None)
    stderr_to_pipe = fd_map.get(2) == ("stdout", None)
    if idx < len(words):
        base = _tok_basename(words[idx])
        if base in {"sh", "bash", "zsh", "dash"}:
            j, saw_c, saw_s, noexec, verbose, info_exit = _parse_shell_opts_detail(words, idx)
            if noexec:
                if verbose and not info_exit and not saw_c and stderr_to_pipe:
                    in_fd = 0 if (saw_s or j >= len(words)) else _fd_path_num(words[j])
                    return [src] if (in_fd is not None and (src := fd_map.get(in_fd)) is not None) else []
                return []
            return [fd_map[0]] if stdout_to_pipe else []
        if base == "tee":
            writes_pipe = stdout_to_pipe
            end_opts = False
            for w in words[idx + 1 :]:
                if not end_opts and w == "--":
                    end_opts = True
                elif not end_opts and w.startswith("-") and w != "-":
                    if w in {"--help", "--version"}:
                        return []
                elif (fd := _fd_path_num(w)) is not None and fd_map.get(fd) == ("stdout", None):
                    writes_pipe = True
            return [fd_map[0]] if writes_pipe else []
        if base == "cat":
            if not stdout_to_pipe:
                return []
            args: list[str] = []
            end_opts = False
            for w in words[idx + 1 :]:
                if not end_opts and w == "--":
                    end_opts = True
                elif not end_opts and w.startswith("-") and w != "-":
                    continue
                else:
                    args.append(w)
            if args:
                return [src for a in args if (fd := (0 if a == "-" else _fd_path_num(a))) is not None and (src := fd_map.get(fd)) is not None]
    return [fd_map[0]] if stdout_to_pipe else []


def _mask_gha_exprs(text: str) -> str:
    if "${{" not in text: return text  # noqa: E701
    out, i, n = [], 0, len(text)
    while i < n:
        if (pos := text.find("${{", i)) < 0: out.append(text[i:]); break  # noqa: E701, E702
        out.append(text[i:pos])
        j, in_sq = pos + 3, False
        while j < n:
            if in_sq:
                if text[j] == "'":
                    if j + 1 < n and text[j + 1] == "'": j += 2; continue  # noqa: E701, E702
                    in_sq = False
            elif text[j] == "'": in_sq = True  # noqa: E701
            elif text[j] == "}" and j + 1 < n and text[j + 1] == "}": out.append("__GHA_EXPR__"); i = j + 2; break  # noqa: E701, E702
            j += 1
        else: out.append(text[pos:]); break  # noqa: E701, E702
    return "".join(out)


def _extract_unquoted_heredoc_cmdsubs(line: str) -> list[str]:
    if "$(" not in line and "`" not in line: return []  # noqa: E701
    out, i, n = [], 0, len(line)
    while i < n:
        if line[i] == "\\": i += 2; continue  # noqa: E701, E702
        if line[i] == "`":
            j = i + 1
            while j < n:
                if line[j] == "\\": j += 2; continue  # noqa: E701, E702
                if line[j] == "`": out.append(line[i + 1 : j]); i = j + 1; break  # noqa: E701, E702
                j += 1
            else: break  # noqa: E701
            continue
        if line[i] == "$" and i + 1 < n and line[i + 1] == "(":
            if i + 2 < n and line[i + 2] == "(": i += 3; continue  # noqa: E701, E702
            depth, in_sq, in_dq, esc, j = 1, False, False, False, i + 2
            while j < n and depth > 0:
                c = line[j]
                if esc: esc = False  # noqa: E701
                elif c == "\\" and not in_sq: esc = True  # noqa: E701
                elif c == "'" and not in_dq: in_sq = not in_sq  # noqa: E701
                elif c == '"' and not in_sq: in_dq = not in_dq  # noqa: E701
                elif not in_sq and not in_dq: depth += 1 if c == "(" else (-1 if c == ")" else 0)  # noqa: E701
                j += 1
            if depth != 0: break  # noqa: E701
            out.append(line[i + 2 : j - 1]); i = j; continue  # noqa: E702
        i += 1
    return out


def _split_shell_segments(run_s: str, *, _hd_depth: int = 0) -> list[str]:
    text = _mask_gha_exprs(run_s).replace("\r\n", "\n").replace("\r", "\n")
    class _SegBuf(list[str]):
        size: int = 0
        def append(self, s: str) -> None:
            self.size += len(s)
            super().append(s)
        def clear(self) -> None:
            self.size = 0
            super().clear()

    segs: list[str] = []
    cur = _SegBuf()
    heredocs: list[list[Any]] = []
    seg_heredocs: dict[int, list[Any]] = {}
    pipe_heredocs: list[list[Any]] = []
    deferred_heredocs: list[list[Any]] = []
    pstack: list[str] = []
    cmd_stack: list[tuple[_SegBuf, bool, bool, dict[int, list[Any]], list[list[Any]]]] = []
    in_sq = in_dq = in_ansic = after_pipe = pending_cont = pending_pipe = False
    arr_depth = 0

    def _finalize_heredoc(hd: list[Any]) -> None:
        _, _, is_exec, quoted, hd_body = hd
        if hd_body and _hd_depth < 2:
            joined = "\n".join(hd_body)
            if is_exec: segs.extend(_split_shell_segments(joined, _hd_depth=_hd_depth + 1))  # noqa: E701
            elif not quoted:
                for sub in _extract_unquoted_heredoc_cmdsubs(joined):
                    segs.extend(_split_shell_segments(sub, _hd_depth=_hd_depth + 1))

    def _flush(*, end_pipeline: bool = False, pipe_stderr: bool = False) -> None:
        nonlocal after_pipe
        if cur:
            raw_s = "".join(cur)
            if s := raw_s.strip():
                segs.append(s)
                if seg_heredocs or (after_pipe and pipe_heredocs):
                    try:
                        words, fd_map = _strip_redirections_and_fds(_scan_segment(raw_s))
                    except ValueError:
                        words, fd_map = [], {0: ("other", None), 1: ("other", None), 2: ("other", None)}
                    if pipe_stderr:
                        fd_map[2] = fd_map[1]
                    if (in_fd := _shell_input_fd(words)) is not None and (in_src := fd_map.get(in_fd)) is not None:
                        if in_src[0] == "heredoc" and (hd := seg_heredocs.get(in_src[1])) is not None:
                            hd[2] = True
                        elif in_src[0] == "pipe" and after_pipe:
                            for hd in pipe_heredocs: hd[2] = True  # noqa: E701
                    if not end_pipeline:
                        sources = _pipe_propagated_sources(words, fd_map)
                        if not any(src[0] == "pipe" for src in sources):
                            pipe_heredocs.clear()
                        for src in sources:
                            if src[0] == "heredoc" and (hd := seg_heredocs.get(src[1])) is not None:
                                pipe_heredocs.append(hd)
            cur.clear()
        seg_heredocs.clear()
        if end_pipeline:
            after_pipe = False
            pipe_heredocs.clear()
            if deferred_heredocs:
                for hd in deferred_heredocs: _finalize_heredoc(hd)  # noqa: E701
                deferred_heredocs.clear()

    def _in_arr() -> bool: return bool(pstack) and pstack[-1] == "arr"  # noqa: E704
    def _in_arith() -> bool: return bool(pstack) and pstack[-1] == "arith"  # noqa: E704

    for raw in text.split("\n"):
        if heredocs and not pending_cont:
            hd = heredocs[0]
            delim, strip_tabs, is_exec, quoted, hd_body = hd
            if (raw.lstrip("\t") if strip_tabs else raw) == delim:
                heredocs.pop(0)
                if pending_pipe: deferred_heredocs.append(hd)  # noqa: E701
                else: _finalize_heredoc(hd)  # noqa: E701
                continue
            if is_exec or not quoted or pending_pipe: hd_body.append(raw)  # noqa: E701
            continue
        esc, line_cont, ends_pipe, i, n = False, False, pending_pipe, 0, len(raw)
        while i < n:
            ch = raw[i]
            if not ch.isspace() and ch != "#": ends_pipe = False  # noqa: E701
            if esc:
                if not _in_arr(): cur.append(ch)  # noqa: E701
                esc = False
            elif ch == "\\" and not in_sq:
                if i + 1 == n and not in_ansic: line_cont = True; break  # noqa: E701, E702
                if not _in_arr(): cur.append(ch)  # noqa: E701
                esc = i + 1 < n
            elif not in_sq and not in_dq and not in_ansic and ch == "$" and i + 1 < n and raw[i + 1] == "'":
                in_ansic = True
                if not _in_arr(): cur.append("$'")  # noqa: E701
                i += 2; continue  # noqa: E702
            elif in_ansic:
                if ch == "'": in_ansic = False  # noqa: E701
                if not _in_arr(): cur.append(ch)  # noqa: E701
            elif not in_sq and ch == "`":
                if pstack and pstack[-1] == "bt":
                    _flush(end_pipeline=True); pstack.pop(); cur, in_dq, after_pipe, seg_heredocs, pipe_heredocs = cmd_stack.pop()  # noqa: E702
                else:
                    if not _in_arr(): cur.append("__SUB__")  # noqa: E701
                    cmd_stack.append((cur, in_dq, after_pipe, seg_heredocs, pipe_heredocs)); cur, in_dq, after_pipe, seg_heredocs, pipe_heredocs = _SegBuf(), False, False, {}, []; pstack.append("bt")  # noqa: E702
            elif not in_sq and ch == "$" and i + 1 < n and raw[i + 1] == "(":
                if i + 2 < n and raw[i + 2] == "(":
                    if not in_dq: pstack.extend(("arith", "arith"))  # noqa: E701
                    if not _in_arr(): cur.append("__ARITH__" if not in_dq else "$((")  # noqa: E701
                    i += 3; continue  # noqa: E702
                if not _in_arr(): cur.append("__SUB__")  # noqa: E701
                cmd_stack.append((cur, in_dq, after_pipe, seg_heredocs, pipe_heredocs)); cur, in_dq, after_pipe, seg_heredocs, pipe_heredocs = _SegBuf(), False, False, {}, []; pstack.append("cmdsub")  # noqa: E702
                i += 2; continue  # noqa: E702
            elif ch == "'" and not in_dq:
                in_sq = not in_sq
                if not _in_arr(): cur.append(ch)  # noqa: E701
            elif ch == '"' and not in_sq:
                in_dq = not in_dq
                if not _in_arr(): cur.append(ch)  # noqa: E701
            elif not in_sq and not in_dq:
                if ch == "#" and (i == 0 or raw[i - 1] in " \t;&|()"): break  # noqa: E701
                if _in_arith():
                    if ch == "(": pstack.append("arith")  # noqa: E701
                    elif ch == ")": pstack.pop()  # noqa: E701
                elif _in_arr():
                    if ch == "(": pstack.append("arr"); arr_depth += 1  # noqa: E701, E702
                    elif ch == ")":
                        pstack.pop(); arr_depth -= 1  # noqa: E702
                        if not _in_arr(): cur.append(")")  # noqa: E701
                elif ch == "(" and i + 1 < n and raw[i + 1] == "(":
                    pstack.extend(("arith", "arith")); cur.append("__ARITH__"); i += 2; continue  # noqa: E702
                elif ch == "(" and cur and cur[-1] == "=" and _ARRAY_LHS_RE.search("".join(cur[-256:])):
                    cur.append("("); pstack.append("arr"); arr_depth += 1  # noqa: E702
                elif ch == "(": _flush(end_pipeline=True); pstack.append("cmd")  # noqa: E701, E702
                elif ch == ")":
                    _flush(end_pipeline=True)
                    if pstack and pstack[-1] == "cmdsub": pstack.pop(); cur, in_dq, after_pipe, seg_heredocs, pipe_heredocs = cmd_stack.pop()  # noqa: E701, E702
                    elif pstack and pstack[-1] == "cmd": pstack.pop()  # noqa: E701
                elif ch == ";": _flush(end_pipeline=True)  # noqa: E701
                elif ch in "&|" and i + 1 < n and raw[i + 1] == ch: _flush(end_pipeline=True); i += 2; continue  # noqa: E701, E702
                elif ch == "|":
                    pipe_stderr = i + 1 < n and raw[i + 1] == "&"
                    _flush(pipe_stderr=pipe_stderr); after_pipe = ends_pipe = True  # noqa: E702
                    if pipe_stderr: i += 2; continue  # noqa: E701, E702
                elif ch == "&" and (i == 0 or raw[i - 1] not in "<>") and (i + 1 >= n or raw[i + 1] != ">"):
                    _flush(end_pipeline=True)
                elif ch == "<" and i + 1 < n and raw[i + 1] == "<":
                    if i + 2 < n and raw[i + 2] == "<": cur.append("<<<"); i += 3; continue  # noqa: E701, E702
                    j = i + 2; strip_tabs = j < n and raw[j] == "-"; j += 1 if strip_tabs else 0  # noqa: E702
                    while j < n and raw[j] in " \t": j += 1  # noqa: E701
                    delim_slice = raw[j : j + 256]
                    try:
                        lx = shlex.shlex(delim_slice, posix=True, punctuation_chars=";&|()<>"); lx.whitespace_split, lx.commenters = True, ""; delim = lx.get_token()  # noqa: E702
                        lxr = shlex.shlex(delim_slice, posix=False, punctuation_chars=";&|()<>"); lxr.whitespace_split, lxr.commenters = True, ""; raw_d = lxr.get_token() or ""  # noqa: E702
                    except ValueError: delim, raw_d = None, ""  # noqa: E701
                    if delim and not all(c in ";&|()<>" for c in delim):
                        hd_entry: list[Any] = [delim, strip_tabs, False, any(c in raw_d for c in ("'", '"', "\\")), []]
                        heredocs.append(hd_entry)
                        seg_heredocs[cur.size] = hd_entry
                    cur.append(raw[i:j]); i = j; continue  # noqa: E702
                else: cur.append(ch)  # noqa: E701
            else:
                if not _in_arr(): cur.append(ch)  # noqa: E701
            i += 1
        pending_pipe = ends_pipe and not in_sq and not in_dq and not in_ansic
        pending_cont = line_cont
        if in_sq or in_dq or in_ansic:
            if not line_cont and not _in_arr(): cur.append("\n")  # noqa: E701
        elif not pending_cont and not pending_pipe and not _in_arr():
            _flush(end_pipeline=True)
    _flush(end_pipeline=True)
    while cmd_stack:
        cur, _, after_pipe, seg_heredocs, pipe_heredocs = cmd_stack.pop(); _flush(end_pipeline=True)  # noqa: E702
    for hd in heredocs:
        _finalize_heredoc(hd)
    return segs


def _skip_shell_prefixes(seg: Sequence[str], *, check_standalone: bool = False) -> tuple[int, bool]:
    idx, n = 0, len(seg)
    while idx < n:
        tok = seg[idx]
        if tok in _SHELL_LEAD_KEYWORDS: idx += 1; continue  # noqa: E701, E702
        if tok == "export": return (n, any(bool(_STANDALONE_ASSIGN_RE.match(t)) for t in seg[idx + 1 :])) if check_standalone else (idx, False)  # noqa: E701
        if _SHELL_ASSIGN_RE.match(tok):
            if check_standalone and _STANDALONE_ASSIGN_RE.match(tok): return idx, True  # noqa: E701
            idx += 1; continue  # noqa: E702
        base = _tok_basename(tok)
        if base == "env":
            idx += 1
            while idx < n and seg[idx].startswith("-"):
                opt = seg[idx]; idx += 2 if opt in {"-u", "-C"} else 1  # noqa: E702
                if opt == "--": break  # noqa: E701
            continue
        if base in {"timeout", "gtimeout"}:
            idx += 1
            while idx < n and seg[idx].startswith("-"):
                opt = seg[idx]; idx += 2 if opt in {"-k", "-s", "--kill-after", "--signal"} else 1  # noqa: E702
                if opt == "--": break  # noqa: E701
            idx += 1; continue  # noqa: E702
        if base in {"uv", "poetry"} and idx + 1 < n and seg[idx + 1] == "run":
            idx += 2
            while idx < n and seg[idx].startswith("-"):
                opt = seg[idx]; idx += 2 if opt in {"--project", "--directory", "--with", "--python", "--spec", "-p"} else 1  # noqa: E702
                if opt == "--": break  # noqa: E701
            continue
        break
    return idx, False


def _segment_has_cm_invocation(seg: Sequence[str], *, _depth: int = 0) -> bool:
    idx, matched_standalone = _skip_shell_prefixes(seg, check_standalone=True)
    if matched_standalone: return True  # noqa: E701
    n = len(seg)
    if idx >= n: return False  # noqa: E701
    cmd_base = _tok_basename(seg[idx])
    if cmd_base == "pipx" and idx + 1 < n and seg[idx + 1] == "run":
        idx += 2
        while idx < n and seg[idx].startswith("-"):
            opt = seg[idx]; idx += 2 if opt in {"--python", "--spec", "-p"} else 1  # noqa: E702
            if opt == "--": break  # noqa: E701
        if idx >= n: return False  # noqa: E701
        pkg = seg[idx].lower()
        return (pkg == "code-mower" or pkg.startswith(("code-mower==", "code-mower["))) and _is_direct_audit_cli(seg[idx + 1 :])
    if cmd_base in {"code-mower", "code-mower.exe"}: return _is_direct_audit_cli(seg[idx + 1 :])  # noqa: E701
    if _PYTHON_BIN_RE.fullmatch(cmd_base):
        j = idx + 1
        while j < n:
            opt = seg[j]
            if opt == "-m":
                mod = seg[j + 1].lower() if j + 1 < n else ""
                if mod in {"code_mower", "code_mower.cli"}: return _is_direct_audit_cli(seg[j + 2 :])  # noqa: E701
                return mod.startswith("code_mower.") and mod[len("code_mower.") :] in _DIRECT_AUDIT_MODULES
            if opt == "-c": return False  # noqa: E701
            if opt == "--": return j + 1 < n and _tok_basename(seg[j + 1]) in _LEGACY_AUDIT_SCRIPT_NAMES  # noqa: E701
            if not opt.startswith("-"): return _tok_basename(opt) in _LEGACY_AUDIT_SCRIPT_NAMES  # noqa: E701
            j += 2 if opt in {"-W", "-X", "--check-hash-based-pycs"} else 1
        return False
    if cmd_base in {"sh", "bash", "zsh", "dash"}:
        j, saw_c, saw_s, noexec = _parse_shell_opts(seg, idx)
        if noexec or j >= n: return False  # noqa: E701
        return (_depth < 2 and _run_has_legacy_cm_cmd(seg[j], _depth=_depth + 1)) if saw_c else (not saw_s and _tok_basename(seg[j]) in _LEGACY_AUDIT_SCRIPT_NAMES)
    return cmd_base in _LEGACY_AUDIT_SCRIPT_NAMES


def _run_has_legacy_cm_cmd(run_s: str, *, _depth: int = 0) -> bool:
    for seg in _split_shell_segments(run_s):
        try:
            words, fd_map = _strip_redirections_and_fds(_scan_segment(seg))
        except ValueError:
            if _INLINE_STANDALONE_ASSIGN_RE.search(seg):
                return True
            continue
        if not words:
            continue
        if _segment_has_cm_invocation(words, _depth=_depth):
            return True
        if (
            _depth < 2
            and (in_fd := _shell_input_fd(words)) is not None
            and (in_src := fd_map.get(in_fd)) is not None
            and in_src[0] == "herestring"
            and in_src[1]
            and _run_has_legacy_cm_cmd(in_src[1], _depth=_depth + 1)
        ):
            return True
    return False


def _workflow_has_cm_invocation(doc: Any) -> bool:
    # Structural YAML check (workflow/job/step `name:`, `runs-on:`, `uses:`, `env:` keys) plus strict-subset step `run:` scan for `CODE_MOWER_STANDALONE_*=` assignments and direct audit commands.
    if not isinstance(doc, Mapping):
        return False
    wf_norm = " ".join(doc["name"].split()).lower() if isinstance(doc.get("name"), str) else ""
    if wf_norm in _LEGACY_WORKFLOW_TITLES or _env_has_legacy_cm_key(doc.get("env")):
        return True
    jobs = doc.get("jobs")
    if not isinstance(jobs, Mapping):
        return False
    for j in (jv for jv in jobs.values() if isinstance(jv, Mapping)):
        if (
            (isinstance(j_name := j.get("name"), str) and j_name.strip().lower() == "code-mower/gate")
            or _runs_on_has_cm_label(j.get("runs-on"))
            or _is_cm_uses(j.get("uses"))
            or _env_has_legacy_cm_key(j.get("env"))
        ):
            return True
        for s in (sv for sv in (j.get("steps") if isinstance(j.get("steps"), list) else ()) if isinstance(sv, Mapping)):
            if (
                _is_cm_uses(s.get("uses"))
                or _env_has_legacy_cm_key(s.get("env"))
                or _step_is_hosted_bridge(s)
                or (isinstance(run_s := s.get("run"), str) and _run_has_legacy_cm_cmd(run_s))
            ):
                return True
    return False


def _sanitize_policy_error(exc: BaseException) -> str:
    msg = " ".join(str(exc).split())
    low = msg.lower()
    if isinstance(exc, yaml.YAMLError) or msg.startswith(f"{policy_spec.POLICY_SPEC_PATH}:"):
        return next((safe for needle, safe in _POLICY_YAML_ERR_MAP if needle in low), "YAML parse error")
    return next((safe for needle, safe in _POLICY_SCHEMA_ERR_MAP if needle in low), "schema validation failed")


def _is_legacy_cm_workflow_name(path: str) -> bool:
    name = Path(path).name.lower()
    if not name.endswith((".yml", ".yaml")):
        return False
    canonical = f"{name[:-5] if name.endswith('.yaml') else name[:-4]}.yml"
    return canonical in _LEGACY_MANAGED_WORKFLOW_NAMES


def _fetch_policy_spec(gh_api: GhApiFn, repo: str, *, timeout: float, default_branch: str | None = None, ref: str | None = None, base_tree: str | None = None, tree_cache: dict[str, Mapping[str, Mapping[str, Any]]] | None = None) -> tuple[policy_spec.PolicySpec | None, str | None, bool, str | None]:
    pol_text, _, pol_st, pol_err = _fetch_file_with_sha(gh_api, repo, policy_spec.POLICY_SPEC_PATH, timeout=timeout, ref=ref, strict_utf8=True)
    if pol_err is not None:
        return (None, None, False, ref) if pol_st == 404 else (None, pol_err, False, ref)
    verified_ref, eff_tree = ref, base_tree
    if eff_tree is None and default_branch:
        ref_obj, _, ref_err = gh_api(f"repos/{repo}/git/ref/heads/{url_parse.quote(default_branch, safe='/')}", timeout=timeout)
        head_sha = str((ref_obj.get("object") or {}).get("sha") or "") if (ref_err is None and isinstance(ref_obj, Mapping) and isinstance(ref_obj.get("object"), Mapping)) else ""
        if ref_err is not None or not _SHA40_RE.fullmatch(head_sha):
            return None, f"cannot verify {policy_spec.POLICY_SPEC_PATH} git tree ({ref_err or 'invalid head ref'})", False, None
        bc_obj, _, bc_err = gh_api(f"repos/{repo}/git/commits/{head_sha}", timeout=timeout)
        eff_tree = str((bc_obj.get("tree") or {}).get("sha") or "") if (bc_err is None and isinstance(bc_obj, Mapping) and isinstance(bc_obj.get("tree"), Mapping)) else ""
        if bc_err is not None or not _SHA40_RE.fullmatch(eff_tree):
            return None, f"cannot verify {policy_spec.POLICY_SPEC_PATH} git tree ({bc_err or 'invalid commit payload'})", False, head_sha
        verified_ref = head_sha
    if eff_tree is not None:
        pol_mode, pol_tree_err = _verify_regular_git_path(gh_api, repo, eff_tree, policy_spec.POLICY_SPEC_PATH, tree_cache=(tree_cache if tree_cache is not None else {}), timeout=timeout)
        if pol_tree_err is not None or pol_mode is None:
            return None, pol_tree_err or "non-regular file", False, verified_ref
        if verified_ref != ref:
            pol_text, _, _, pol_err = _fetch_file_with_sha(gh_api, repo, policy_spec.POLICY_SPEC_PATH, timeout=timeout, ref=verified_ref, strict_utf8=True)
            if pol_err is not None:
                return None, pol_err, False, verified_ref
    if pol_text is None:
        return None, "missing or invalid file content", False, verified_ref
    try:
        return policy_spec.load_policy_spec_text(pol_text), None, False, verified_ref
    except (policy_spec.PolicySpecError, cm_config.ConfigError, ValueError) as exc:
        return None, _sanitize_policy_error(exc), True, verified_ref


def _check_legacy_config_conflict(gh_api: GhApiFn, repo: str, *, timeout: float, ref: str | None = None) -> str | None:
    _, _, leg_st, leg_err = _fetch_file_with_sha(gh_api, repo, cm_config.LEGACY_CONFIG_REL_PATH, timeout=timeout, ref=ref)
    if leg_err is None or (isinstance(leg_err, str) and leg_err.startswith("non-regular file type:")):
        return f"ambiguous repo configuration: both {policy_spec.POLICY_SPEC_PATH} and {cm_config.LEGACY_CONFIG_REL_PATH} exist"
    if leg_st != 404:
        return f"cannot verify {cm_config.LEGACY_CONFIG_REL_PATH} absence: {leg_err}"
    return None


def _has_legacy_cm_workflows_at_ref(gh_api: GhApiFn, repo: str, base_sha: str, *, timeout: float) -> tuple[bool, str | None]:
    wf_entries, wf_st, wf_err = gh_api(f"repos/{repo}/contents/.github/workflows?ref={url_parse.quote(base_sha, safe='')}", timeout=timeout)
    if wf_err is not None:
        return (False, None) if wf_st == 404 else (False, f"cannot inspect .github/workflows: {wf_err}")
    if not isinstance(wf_entries, list):
        return False, "cannot inspect .github/workflows: invalid response"
    if any(isinstance(e, Mapping) and e.get("type") != "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml")) for e in wf_entries):
        return False, "non-regular workflow entry in .github/workflows"
    wfs = [str(e["path"]) for e in wf_entries if isinstance(e, Mapping) and e.get("type") == "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml"))]
    if len(wfs) > MAX_WORKFLOW_FILES:
        return False, f"workflow count ({len(wfs)}) exceeds scan limit"
    for wf_p in wfs:
        if _is_legacy_cm_workflow_name(wf_p):
            return True, None
        wf_t, _, _, err = _fetch_file_with_sha(gh_api, repo, wf_p, timeout=timeout, ref=base_sha, strict_utf8=True)
        if err is not None or wf_t is None:
            return False, f"unreadable {wf_p}: {err or 'empty'}"
        try:
            doc = yaml.load(wf_t, Loader=yaml.BaseLoader)
        except (yaml.YAMLError, ValueError, TypeError, RecursionError):
            return False, f"invalid YAML in {wf_p}"
        if _workflow_has_cm_invocation(doc):
            return True, None
    return False, None


def _evaluate_pins(
    repo: str,
    pins: Sequence[Mapping[str, str | None]],
    read_errors: Mapping[str, str],
    target_ver: str,
    target_sha: str | None,
    *,
    zero_workflow_policy: policy_spec.PolicySpec | None = None,
    policy_invalid_error: str | None = None,
) -> DoctorCheck:
    cname, safe_ref = f"fleet.repo.{repo}.version_pin", (lambda r: r if (_SHA40_RE.fullmatch(r) or _norm_ver(r) is not None) else "<redacted>")
    safe_pins = [{"source": str(p.get("source") or ""), "ref": safe_ref(str(p.get("ref") or "")), "comment": _norm_ver(p.get("comment")), "kind": str(p.get("kind") or "version")} for p in pins]
    if policy_invalid_error is not None and not read_errors:
        return DoctorCheck(
            cname, STATUS_FAIL, f"invalid {policy_spec.POLICY_SPEC_PATH}: {policy_invalid_error}",
            detail={"repo": repo, "mode": "policy_v2_invalid", "policy_path": policy_spec.POLICY_SPEC_PATH, "policy_error": policy_invalid_error, "read_errors": {policy_spec.POLICY_SPEC_PATH: policy_invalid_error}, "pins": safe_pins},
            remediation=f"Fix `{policy_spec.POLICY_SPEC_PATH}` or regenerate it with `code-mower init --zero-workflow`.",
        )
    all_errors = dict(read_errors)
    if policy_invalid_error is not None:
        all_errors.setdefault(policy_spec.POLICY_SPEC_PATH, f"invalid policy spec: {policy_invalid_error}")
    if all_errors: return DoctorCheck(cname, STATUS_FAIL, f"unreadable pin file(s): {', '.join(f'{k} ({v})' for k, v in all_errors.items())}", detail={"repo": repo, "read_errors": all_errors, "pins": safe_pins})  # noqa: E701
    if zero_workflow_policy is not None and not pins:
        return DoctorCheck(
            cname, STATUS_PASS,
            f"managed via {policy_spec.POLICY_SPEC_PATH} (Cloud Gate + worker, preset={zero_workflow_policy.preset}; zero workflow/pin files required)",
            detail={"repo": repo, "mode": "cloud_zero_workflow", "policy_path": policy_spec.POLICY_SPEC_PATH, "policy_preset": zero_workflow_policy.preset, "gate_publisher": zero_workflow_policy.gate_publisher, "lanes": list(zero_workflow_policy.lanes), "pins": []},
        )
    if not pins: return DoctorCheck(cname, STATUS_WARN, "no Code Mower workflow or standalone pin found", detail={"repo": repo, "pins": []})  # noqa: E701
    mismatches, unverified, shas_seen = [], [], set()
    for pin in pins:
        ref, src, comment, kind = str(pin.get("ref") or ""), str(pin.get("source") or ""), _norm_ver(pin.get("comment")), str(pin.get("kind") or "version")
        if _SHA40_RE.fullmatch(ref):
            shas_seen.add(ref.lower())
            if target_sha and ref.lower() != target_sha.lower(): mismatches.append(f"{src}@{ref[:8]}" + (f" (# v{comment})" if comment else ""))  # noqa: E701
            elif comment and not _vers_equal(comment, target_ver): mismatches.append(f"{src}@{ref[:8]} (# v{comment} != v{target_ver})")  # noqa: E701
            elif not target_sha: unverified.append(f"{src}@{ref[:8]}")  # noqa: E701
        elif kind == "git_ref": (mismatches.append(f"{src}@{safe_ref(ref)} != v{target_ver}") if ref != f"v{target_ver}" else (unverified.append(f"{src}@{safe_ref(ref)}") if not target_sha else None))  # noqa: E701
        elif not (ver := _norm_ver(ref)) or not _vers_equal(ver, target_ver): mismatches.append(f"{src}@{safe_ref(ref)} != v{target_ver}")  # noqa: E701
    if len(shas_seen) > 1 and not mismatches: mismatches.append("conflicting commit SHA pins across files")  # noqa: E701
    detail = {"repo": repo, "target_version": target_ver, "target_sha": target_sha, "pins": safe_pins, "mismatches": mismatches}
    return DoctorCheck(cname, STATUS_FAIL, f"version/pin drift vs v{target_ver}: {', '.join(mismatches)}", detail=detail, remediation="Run `code-mower upgrade` in this repository to align pins.") if mismatches else (DoctorCheck(cname, STATUS_WARN, f"SHA pin unverified (target commit SHA unknown): {', '.join(unverified)}", detail=detail) if unverified else DoctorCheck(cname, STATUS_PASS, f"pins match v{target_ver}", detail=detail))
_JS_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*\Z", re.ASCII)
_JS_SINGLE_STR_RE = re.compile(r"^'[^'\\\x00-\x1f]*'\Z")


def _parse_js_export_line(line: str) -> tuple[str, str] | None:
    if not line.startswith("export") or len(line) <= 6 or line[6] not in (" ", "\t"):
        return None
    rest = line[6:].lstrip(" \t")
    if not rest.startswith("const") or len(rest) <= 5 or rest[5] not in (" ", "\t"):
        return None
    rest = rest[5:].lstrip(" \t")
    if "=" not in rest:
        return None
    lhs, rhs = rest.split("=", 1)
    key = lhs.rstrip(" \t")
    if not _JS_IDENT_RE.fullmatch(key):
        return None
    raw_lit = rhs.strip(" \t")
    if raw_lit.endswith(";"):
        raw_lit = raw_lit[:-1].rstrip(" \t")
    if raw_lit.endswith("const"):
        before_const = raw_lit[:-5]
        if before_const and before_const[-1] in (" ", "\t"):
            before_as = before_const.rstrip(" \t")
            if before_as.endswith("as"):
                before_as_sep = before_as[:-2]
                if before_as_sep and before_as_sep[-1] in (" ", "\t"):
                    raw_lit = before_as_sep.rstrip(" \t")
    return (key, raw_lit) if raw_lit else None


def _parse_js_release_facts(rf_path: str, rf_text: str) -> tuple[list[tuple[str, str]], str | None]:
    rf_text = rf_text.removeprefix("\ufeff")
    if any(ch in rf_text for ch in ("\u2028", "\u2029", "\x00")):
        return [], "unsupported JS release-facts syntax"
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_line in rf_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip(" \t")
        if not line or line.startswith("//"):
            continue
        parsed = _parse_js_export_line(line)
        if parsed is None:
            return [], "unsupported JS release-facts syntax"
        key, raw_lit = parsed
        if key in seen:
            return [], f"duplicate JS export: {key}"
        seen.add(key)
        if _JS_SINGLE_STR_RE.fullmatch(raw_lit):
            val: Any = raw_lit[1:-1]
        else:
            try:
                val = json.loads(raw_lit)
            except (ValueError, RecursionError):
                return [], f"unparsed {key} declaration"
            if not (val is None or isinstance(val, (str, bool, int)) or (isinstance(val, float) and math.isfinite(val))):
                return [], f"unparsed {key} declaration"
        if key in _JS_TRACKED_KEYS:
            if not isinstance(val, str):
                return [], f"unparsed {key} declaration"
            norm_val = val
            if key == "CODE_MOWER_CLIENT_PACKAGE_SPEC":
                norm_val = pm.group(1) if (pm := _JS_PKG_SPEC_RE.fullmatch(val)) else ""
            items.append((f"{rf_path}:{key}", norm_val))
    return items, None


def _extract_release_fact_items(rf_path: str, rf_text: str) -> tuple[list[tuple[str, str]], str | None]:
    if rf_path.lower().endswith((".js", ".mjs", ".cjs", ".ts")):
        return _parse_js_release_facts(rf_path, rf_text)
    rf_data = _json_or_none(rf_text)
    if not isinstance(rf_data, Mapping):
        return [], "invalid JSON"
    rf_items = [(f"{rf_path}:{k}", v.strip()) for k in ("version", "latestVersion", "latest_version", "cliVersion", "publicClientVersion", "release") if isinstance(v := rf_data.get(k), str) and v.strip()] + ([(f"{rf_path}:publicClient.version", rf_pub["version"].strip())] if isinstance(rf_pub := rf_data.get("publicClient"), Mapping) and isinstance(rf_pub.get("version"), str) and rf_pub["version"].strip() else [])
    return rf_items, None


def _check_web_metadata(gh_api: GhApiFn, repo: str, target_ver: str, *, timeout: float) -> DoctorCheck | None:
    cname = f"fleet.repo.{repo}.web_metadata"
    pkg_text, status, err = _fetch_file(gh_api, repo, "package.json", timeout=timeout)
    if err is not None: return None if status == 404 else DoctorCheck(cname, STATUS_WARN, f"could not read package.json: {err}", detail={"repo": repo})  # noqa: E701
    if not isinstance(pkg := _json_or_none(pkg_text or ""), Mapping) or ("codemower" in pkg and not isinstance(pkg.get("codemower"), Mapping)): return DoctorCheck(cname, STATUS_FAIL, "package.json is invalid JSON or invalid codemower block", detail={"repo": repo})  # noqa: E701
    if not isinstance(cm := pkg.get("codemower"), Mapping): return None  # noqa: E701
    observed, drifted, pub, safe_ver = {}, [], cm.get("publicClient"), (lambda val: val if _norm_ver(val) is not None else "<redacted>")
    raw_pub = pub.get("version") if isinstance(pub, Mapping) else cm.get("version")
    if isinstance(raw_pub, str) and (rp := raw_pub.strip()):
        observed["package.json:codemower.publicClient.version"] = safe_ver(rp)
        if not (norm := _norm_ver(rp)) or not _vers_equal(norm, target_ver):
            drifted.append(f"package.json ({safe_ver(rp)} != v{target_ver})")
    else:
        drifted.append("package.json codemower.publicClient.version missing")
    declared_rf, rf_clean = cm.get("releaseFactsPath"), (cm.get("releaseFactsPath").strip() if isinstance(cm.get("releaseFactsPath"), str) else "")
    rf_valid = bool(rf_clean) and _safe_ref(rf_clean) and not any(c in rf_clean for c in ("\\", "?", "#"))
    if declared_rf is not None and not rf_valid: drifted.append("invalid codemower.releaseFactsPath")  # noqa: E701
    rf_found, rf_found_path = False, None
    for rf_path in dict.fromkeys(([rf_clean] if rf_valid else []) if declared_rf is not None else RELEASE_FACTS_CANDIDATES):
        rf_text, rf_status, rf_err = _fetch_file(gh_api, repo, rf_path, timeout=timeout)
        if rf_err is not None and rf_status == 404 and declared_rf is None: continue  # noqa: E701
        rf_found, rf_found_path = True, rf_path
        if rf_err is not None:
            drifted.append(f"{rf_path} {'missing (HTTP 404)' if rf_status == 404 else f'unreadable ({rf_err})'}")
            break
        rf_items, rf_parse_err = _extract_release_fact_items(rf_path, rf_text or "")
        if rf_parse_err is not None:
            drifted.append(f"{rf_path} unreadable ({rf_parse_err})")
            break
        drifted.extend([f"{rf_path} missing version field"] if not rf_items else [f"{lb} ({safe_ver(v)} != v{target_ver})" for lb, v in rf_items if (observed.__setitem__(lb, safe_ver(v)) or (v != f"v{target_ver}" if lb.endswith(":CODE_MOWER_CLIENT_RELEASE_TAG") else (not (n := _norm_ver(v)) or not _vers_equal(n, target_ver))))])
        break
    detail = {"repo": repo, "target_version": target_ver, "observed": observed, "drifted": drifted, "release_facts_found": rf_found, **({"release_facts_path": rf_found_path} if rf_found_path else {})}
    return DoctorCheck(cname, STATUS_FAIL, f"web metadata drift: {', '.join(drifted)}", detail=detail, remediation="Sync package.json codemower.publicClient.version and release-facts with the latest release.") if drifted else (DoctorCheck(cname, STATUS_PASS, f"web metadata aligned at v{target_ver}", detail=detail) if rf_found else DoctorCheck(cname, STATUS_WARN, f"package.json aligned at v{target_ver}, but no release-facts file found", detail=detail))
def _yaml_job_comments(text: str) -> dict[tuple[str, str], str]:
    root, lines = yaml.compose(text, Loader=yaml.BaseLoader), text.splitlines()
    mget = lambda n, k: next((v for kn, v in n.value if isinstance(kn, yaml.ScalarNode) and kn.value == k), None) if isinstance(n, yaml.MappingNode) else None  # noqa: E731
    jobs = mget(root, "jobs")
    return {(jk.value, fld): m.group(1) for jk, jv in (jobs.value if isinstance(jobs, yaml.MappingNode) else ()) if isinstance(jk, yaml.ScalarNode) for fld, nd in (("uses", mget(jv, "uses")), ("runtime_ref", mget(mget(jv, "with"), "runtime_ref"))) if isinstance(nd, yaml.ScalarNode) and nd.end_mark.line < len(lines) and (m := re.match(r"^[ \t]*#[ \t]*(\S+)", lines[nd.end_mark.line][nd.end_mark.column:]))}
def _scan_closed_prs_for_branches(
    gh_api: GhApiFn,
    repo: str,
    default_branch: str,
    candidate_pairs: Sequence[tuple[str, str]] | set[tuple[str, str]],
    *,
    timeout: float,
    owner_login: str | None = None,
    max_lookups: int = MAX_BRANCH_PR_LOOKUPS,
) -> tuple[dict[tuple[str, str], str], int, int, int, int, str | None]:
    ordered = sorted({(name, sha.lower()) for name, sha in candidate_pairs})
    if not ordered:
        return {}, 0, 0, 0, 0, None
    eff_owner = (owner_login or repo.split("/", 1)[0]).strip()
    q_base = url_parse.quote(default_branch, safe="")
    limit = max(0, max_lookups)
    to_lookup = ordered[:limit]
    skipped_branches = len(ordered) - len(to_lookup)
    merged_commits: dict[tuple[str, str], str] = {}
    scanned_prs, lookups_made, branch_truncated = 0, 0, 0
    for branch_name, expected_sha in to_lookup:
        q_head = url_parse.quote(f"{eff_owner}:{branch_name}", safe="")
        batch, _, err = gh_api(
            f"repos/{repo}/pulls?state=closed&head={q_head}&base={q_base}&per_page={CLOSED_PR_LOOKUP_PER_PAGE}",
            timeout=timeout,
        )
        if err is not None or not isinstance(batch, list):
            return merged_commits, scanned_prs, lookups_made, skipped_branches, branch_truncated, err or "unexpected API payload shape"
        lookups_made, scanned_prs = lookups_made + 1, scanned_prs + len(batch)
        matched = False
        for pr in batch:
            if (
                isinstance(pr, Mapping)
                and pr.get("merged_at")
                and isinstance(head := pr.get("head"), Mapping)
                and isinstance(base := pr.get("base"), Mapping)
                and str(base.get("ref") or "") == default_branch
                and isinstance(hrepo := head.get("repo"), Mapping)
                and str(hrepo.get("full_name") or "").lower() == repo.lower()
                and str(head.get("ref") or "") == branch_name
                and _SHA40_RE.fullmatch(hsha := str(head.get("sha") or "").lower())
                and hsha == expected_sha
                and _SHA40_RE.fullmatch(msha := str(pr.get("merge_commit_sha") or "").lower())
            ):
                merged_commits.setdefault((branch_name, expected_sha), msha)
                matched = True
                break
        if not matched and len(batch) >= CLOSED_PR_LOOKUP_PER_PAGE:
            branch_truncated += 1
    return merged_commits, scanned_prs, lookups_made, skipped_branches, branch_truncated, None


def _inspect_repo(repo: str, *, target_ver: str, target_sha: str | None, prune_merged_branches: bool, timeout: float, gh_host: str, gh_api: GhApiFn, prune_branch: PruneBranchFn) -> dict[str, Any]:
    checks: list[DoctorCheck] = []
    def _add(suffix: str, st: str, msg: str, **kw: Any) -> None:
        checks.append(DoctorCheck(f"fleet.repo.{repo}.{suffix}", st, msg, **kw))
    meta, _, meta_err = gh_api(f"repos/{repo}", timeout=timeout)
    if meta_err is not None or not isinstance(meta, Mapping):
        _add("access", STATUS_FAIL, f"cannot inspect {repo}: {meta_err or 'invalid response'}", detail={"repo": repo})
        return {"repo": repo, "checks": checks, "vars": None, "vars_error": meta_err or "repo metadata unavailable"}
    default_branch, owner_login, owner_type, has_forks, pins, pin_errs, legacy_pat_labeler = str(meta.get("default_branch") or "main"), repo.split("/", 1)[0], (str(meta["owner"].get("type") or "").strip().lower() if isinstance(meta.get("owner"), Mapping) else ""), (bool(meta.get("fork")) or int(meta.get("forks_count") or 0) > 0), [], {}, False
    clone_host = (url_parse.urlsplit(str(meta.get("clone_url") or meta.get("html_url") or "")).hostname or "").lower()
    wf_entries, wf_st, wf_err = gh_api(f"repos/{repo}/contents/.github/workflows", timeout=timeout)
    wf_list_ok = wf_err is None and isinstance(wf_entries, list)
    all_wf = sorted(str(e["path"]) for e in wf_entries if isinstance(e, Mapping) and e.get("type") == "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml"))) if wf_list_ok else []
    has_non_regular_wf = wf_list_ok and any(isinstance(e, Mapping) and e.get("type") != "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml")) for e in wf_entries)
    if (wf_err is not None and wf_st != 404) or (wf_err is None and not isinstance(wf_entries, list)) or has_non_regular_wf or len(all_wf) > MAX_WORKFLOW_FILES:
        pin_errs[".github/workflows"] = (
            wf_err if (wf_err is not None and wf_st != 404)
            else ("unexpected .github/workflows listing" if (wf_err is None and not isinstance(wf_entries, list))
                  else ("non-regular workflow entry in .github/workflows" if has_non_regular_wf
                        else f"workflow count ({len(all_wf)}) exceeds scan limit ({MAX_WORKFLOW_FILES})"))
        )
    has_standalone_pin, has_step_cm_uses = False, False
    for path in [*all_wf[:MAX_WORKFLOW_FILES], STANDALONE_PIN_PATH]:
        text, st_code, err = _fetch_file(gh_api, repo, path, timeout=timeout)
        if err is not None and (st_code != 404 or path != STANDALONE_PIN_PATH):
            pin_errs[path] = err
            if Path(path).name.lower() in LABELER_WORKFLOW_NAMES: legacy_pat_labeler = True  # noqa: E701
        elif err is None and text is not None:
            if path == STANDALONE_PIN_PATH:
                has_standalone_pin = True
            non_cmt = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
            if path.endswith(".env"):
                if any(um.group("url").rstrip("/").lower() not in _UPSTREAM_URLS for um in _STANDALONE_URL_RE.finditer(non_cmt)):
                    pin_errs[f"{path}:source_url"] = "unexpected standalone repo URL"
                if _STANDALONE_OVR_RE.search(non_cmt):
                    pin_errs[f"{path}:standalone_override"] = "unpinned standalone command/path override"
                pins.extend({"source": path, "ref": m.group("ref"), "comment": None, "kind": "git_ref"} for m in _STANDALONE_REF_RE.finditer(non_cmt))
            else:
                is_lbl_wf = Path(path).name.lower() in LABELER_WORKFLOW_NAMES
                try:
                    parsed_wf, job_cmts = yaml.load(text, Loader=yaml.BaseLoader), _yaml_job_comments(text)
                except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
                    pin_errs[path] = f"YAML parse error ({exc.__class__.__name__})"
                    if is_lbl_wf: legacy_pat_labeler = True  # noqa: E701
                    continue
                if is_lbl_wf and not _workflow_has_app_secrets(parsed_wf):
                    legacy_pat_labeler = True
                if _workflow_has_cm_invocation(parsed_wf):
                    has_step_cm_uses = True
                if isinstance(parsed_wf, Mapping) and isinstance(jobs := parsed_wf.get("jobs"), Mapping):
                    wf_pins = []
                    for jn, j in jobs.items():
                        if isinstance(j, Mapping) and isinstance(u := j.get("uses"), str) and u.lower().startswith("codemower-ai/code-mower/.github/workflows/") and "@" in u:
                            u_path, r = (p.strip() for p in u.rsplit("@", 1))
                            rr = str(j["with"]["runtime_ref"]).strip() if (isinstance(j.get("with"), Mapping) and j["with"].get("runtime_ref") is not None) else ""
                            wf_pins.append({"source": path, "ref": r, "comment": job_cmts.get((str(jn), "uses")), "kind": "git_ref"})
                            if rr: wf_pins.append({"source": path, "ref": rr, "comment": job_cmts.get((str(jn), "runtime_ref")), "kind": "git_ref"})  # noqa: E701
                            elif u_path.lower() in _REQ_RUNTIME_REUSABLES: pin_errs[f"{path}:{jn}.runtime_ref"] = "missing required runtime_ref"  # noqa: E701
                    env_maps = [e for e in (parsed_wf.get("env"), *(j.get("env") for j in jobs.values() if isinstance(j, Mapping)), *(s.get("env") for j in jobs.values() if isinstance(j, Mapping) and isinstance(j.get("steps"), list) for s in j["steps"] if isinstance(s, Mapping))) if isinstance(e, Mapping)]
                    for em in env_maps:
                        if any(isinstance(em.get(k), str) and em[k].strip() for k in _STANDALONE_OVR_KEYS):
                            pin_errs[f"{path}:standalone_override"] = "unpinned standalone command/path override"
                        if isinstance(su := em.get("CODE_MOWER_STANDALONE_REPO_URL"), str) and (su_c := su.strip()):
                            if "${{" in su_c or su_c.rstrip("/").lower() not in _UPSTREAM_URLS:
                                pin_errs[f"{path}:source_url"] = "unverifiable or unexpected standalone repo URL"
                        if isinstance(sr := em.get("CODE_MOWER_STANDALONE_REF"), str) and (sr_c := sr.strip()):
                            if "${{" in sr_c: pin_errs[f"{path}:standalone_ref"] = "unverifiable dynamic standalone ref"  # noqa: E701
                            else: wf_pins.append({"source": path, "ref": sr_c, "comment": None, "kind": "git_ref"})  # noqa: E701
                else:
                    wf_uses = [{"source": path, "ref": m.group("ref"), "comment": m.group("comment"), "kind": "git_ref"} for m in _WORKFLOW_USES_RE.finditer(non_cmt)]
                    wf_pins = wf_uses + ([{"source": path, "ref": m.group("ref"), "comment": m.group("comment"), "kind": "git_ref"} for m in _RUNTIME_REF_RE.finditer(non_cmt)] if wf_uses else [])
                pins.extend(wf_pins)
    pol_spec, pol_err, pol_invalid, pol_ref = _fetch_policy_spec(gh_api, repo, timeout=timeout, default_branch=default_branch)
    if pol_err is not None and not pol_invalid:
        pin_errs[policy_spec.POLICY_SPEC_PATH] = pol_err
    elif pol_spec is not None and (conflict_err := _check_legacy_config_conflict(gh_api, repo, timeout=timeout, ref=pol_ref)):
        if conflict_err.startswith("ambiguous"):
            pol_err, pol_invalid = conflict_err, True
        else:
            pin_errs[cm_config.LEGACY_CONFIG_REL_PATH] = conflict_err
        pol_spec = None
    has_legacy_cm_wf = (
        (".github/workflows" in pin_errs)
        or has_non_regular_wf
        or has_step_cm_uses
        or any(_is_legacy_cm_workflow_name(wf) for wf in all_wf)
        or any(str(p.get("source") or "").startswith(".github/workflows/") for p in pins)
    )
    if (
        pol_spec is not None
        and pol_err is None
        and pol_spec.gate_publisher == "cloud_app"
        and pol_ref is not None
        and not has_legacy_cm_wf
        and not has_standalone_pin
        and not pins
        and not pin_errs
    ):
        _, _, pin_ref_st, pin_ref_err = _fetch_file_with_sha(gh_api, repo, STANDALONE_PIN_PATH, timeout=timeout, ref=pol_ref)
        if pin_ref_err is None or (isinstance(pin_ref_err, str) and pin_ref_err.startswith("non-regular file type:")):
            pin_errs[STANDALONE_PIN_PATH] = "standalone pin detected at policy revision (repository changed during inspection)"
        elif pin_ref_st != 404:
            pin_errs[STANDALONE_PIN_PATH] = pin_ref_err
        else:
            has_wf_at_ref, wf_ref_err = _has_legacy_cm_workflows_at_ref(gh_api, repo, pol_ref, timeout=timeout)
            if wf_ref_err is not None:
                pin_errs[".github/workflows"] = wf_ref_err
            elif has_wf_at_ref:
                pin_errs[".github/workflows"] = "legacy workflow detected at policy revision (repository changed during inspection)"
    is_pure_zero_workflow = (
        pol_spec is not None
        and pol_err is None
        and pol_spec.gate_publisher == "cloud_app"
        and pol_ref is not None
        and not has_legacy_cm_wf
        and not has_standalone_pin
        and not pins
        and not pin_errs
    )
    if not is_pure_zero_workflow and not pins and not pin_errs and not pol_invalid:
        py_text, py_st, py_err = _fetch_file(gh_api, repo, "pyproject.toml", timeout=timeout)
        if py_err is not None and py_st != 404:
            pin_errs["pyproject.toml"] = py_err
        elif py_err is None and py_text and _PYPROJECT_NAME_RE.search(py_text) and (m := _PYPROJECT_VER_RE.search(py_text)):
            pins.append({"source": "pyproject.toml", "ref": m.group(1), "comment": None})
    has_cm_workflows = (".github/workflows" in pin_errs) or any(str(p.get("source") or "").startswith(".github/workflows/") for p in pins) or any(Path(wf).name.lower() in CREDENTIAL_WORKFLOW_NAMES for wf in all_wf)
    checks.extend([
        _evaluate_pins(
            repo, pins, pin_errs, target_ver, target_sha,
            zero_workflow_policy=(pol_spec if is_pure_zero_workflow else None),
            policy_invalid_error=(pol_err if pol_invalid else None),
        ),
        _check_branch_protection(gh_api, repo, default_branch, timeout=timeout),
        _check_repo_credentials(gh_api, repo, timeout=timeout, has_cm_workflows=has_cm_workflows, legacy_pat_labeler=legacy_pat_labeler, cloud_zero_workflow=is_pure_zero_workflow),
        *([w] if (w := _check_web_metadata(gh_api, repo, target_ver, timeout=timeout)) else []),
    ])
    raw_vars, vars_trunc, vars_err = _gh_paginated(gh_api, f"repos/{repo}/actions/variables", timeout=timeout, item_key="variables")
    vars_err, repo_vars = ("repo variables list truncated", None) if vars_trunc else (vars_err, ({str(v["name"]): str(v.get("value", "")).strip() for v in raw_vars if isinstance(v, Mapping) and isinstance(v.get("name"), str)} if (vars_err is None and raw_vars is not None) else None))
    open_prs, open_trunc, open_err = _gh_paginated(gh_api, f"repos/{repo}/pulls?state=open", timeout=timeout)
    open_refs, open_items = set(), []
    if open_err is not None or open_prs is None:
        _add("open_prs", STATUS_FAIL, f"failed to list open PRs: {open_err}", detail={"repo": repo})
    else:
        for pr in (p for p in open_prs if isinstance(p, Mapping)):
            h_ref, b_ref = (str((pr.get("head") or {}).get("ref") or "") if isinstance(pr.get("head"), Mapping) else ""), (str((pr.get("base") or {}).get("ref") or "") if isinstance(pr.get("base"), Mapping) else "")
            open_refs.update(r for r in (h_ref, b_ref) if r)
            open_items.append({"number": pr.get("number"), "head_ref": h_ref, "base_ref": b_ref, "draft": bool(pr.get("draft", False))})
        pr_nums = ", ".join(f"#{p['number']}" for p in open_items[:5] if p.get("number") is not None)
        _add("open_prs", STATUS_WARN if open_items else STATUS_PASS, (f"{len(open_items)} open PR(s): {pr_nums}" + ("..." if len(open_items) > 5 else "")) if open_items else "0 open PRs", detail={"repo": repo, "count": len(open_items), "truncated": open_trunc, "pull_requests": open_items})
    branches, br_trunc, br_err = _gh_paginated(gh_api, f"repos/{repo}/branches", timeout=timeout)
    if br_err is not None or branches is None or open_err is not None:
        _add("orphan_branches", STATUS_FAIL, f"cannot inspect branches safely: {br_err or open_err}", detail={"repo": repo})
    else:
        candidates = [
            (name, sha)
            for name, sha in sorted(((str(b.get("name") or ""), str((b.get("commit") or {}).get("sha") or "").lower() if isinstance(b.get("commit"), Mapping) else "") for b in branches if isinstance(b, Mapping) and not bool(b.get("protected"))), key=lambda pair: pair[0])
            if _safe_ref(name) and name != default_branch and name not in open_refs and _SHA40_RE.fullmatch(sha)
        ]
        merged_commits, closed_prs_scanned, closed_pages_scanned, closed_skipped, closed_per_branch_trunc, closed_err = _scan_closed_prs_for_branches(gh_api, repo, default_branch, candidates, owner_login=owner_login, timeout=timeout)
        closed_trunc = bool(closed_skipped or closed_per_branch_trunc)
        confirmed, squash_only, cmp_calls, cmp_errors, cmp_skipped, unconfirmed = [], [], 0, 0, 0, 0
        for name, sha in candidates:
            if (msha := merged_commits.get((name, sha))) is None: unconfirmed += 1; continue  # noqa: E701, E702
            if cmp_calls >= MAX_COMPARE_CHECKS or not _safe_ref(default_branch): cmp_skipped += 1; continue  # noqa: E701, E702
            cmp_calls += 1
            cd, _, ce = gh_api(f"repos/{repo}/compare/{url_parse.quote(default_branch, safe='/')}...{sha}", timeout=timeout)
            if ce is not None or not isinstance(cd, Mapping): cmp_errors += 1  # noqa: E701
            elif cd.get("status") in {"behind", "identical"} and cd.get("ahead_by") == 0: confirmed.append((name, sha))  # noqa: E701
            elif cmp_calls >= MAX_COMPARE_CHECKS: cmp_skipped += 1  # noqa: E701
            else:
                cmp_calls += 1
                mcd, _, mce = gh_api(f"repos/{repo}/compare/{url_parse.quote(default_branch, safe='/')}...{msha}", timeout=timeout)
                if mce is not None or not isinstance(mcd, Mapping): cmp_errors += 1  # noqa: E701
                elif mcd.get("status") in {"behind", "identical"} and mcd.get("ahead_by") == 0: squash_only.append(name)  # noqa: E701
        incomplete, conf_names = [
            *([f"closed PR lookup failed ({closed_err})"] if closed_err else []),
            *(["branch list truncated"] if br_trunc else []),
            *([f"{cmp_errors} compare call(s) failed"] if cmp_errors else []),
            *([f"{cmp_skipped} branch(es) exceeded compare cap"] if cmp_skipped else []),
            *([f"closed PR lookup capped at {MAX_BRANCH_PR_LOOKUPS} branch(es); {closed_skipped} candidate branch(es) skipped"] if closed_skipped else []),
            *([f"closed PR lookup capped at {CLOSED_PR_LOOKUP_PER_PAGE} PR(s) per branch; {closed_per_branch_trunc} candidate branch(es) unmatched"] if closed_per_branch_trunc else []),
        ], [n for n, _ in confirmed]
        scan_meta = {"candidate_branches": len(candidates), "closed_prs_scanned": closed_prs_scanned, "closed_pr_pages_scanned": closed_pages_scanned, "closed_pr_history_truncated": closed_trunc, "unconfirmed_branches": unconfirmed}
        if prune_merged_branches and confirmed and (open_trunc or closed_err):
            _add("orphan_branches", STATUS_FAIL, "refusing to prune branches because open PR list was truncated" if open_trunc else f"refusing to prune branches because closed PR lookup failed ({closed_err})", detail={"repo": repo, "confirmed_merged": conf_names, "squash_merged": squash_only, "incomplete": incomplete, **scan_meta})
        elif prune_merged_branches and confirmed:
            pruned, prune_errors, eff_host = [], {}, (clone_host or gh_host)
            for bname, exp_sha in confirmed:
                err_msg: str | None = (f"host mismatch ({clone_host} != {gh_host})" if (clone_host and clone_host != gh_host.lower()) else ("automatic pruning disabled on forks or forked repos (may back cross-repo PRs)" if has_forks else None))
                if err_msg is None:
                    live_meta, _, lm_err = gh_api(f"repos/{repo}", timeout=timeout)
                    ok_m = lm_err is None and isinstance(live_meta, Mapping)
                    live_def, live_full, live_owner = (str(live_meta.get("default_branch") or ""), str(live_meta.get("full_name") or ""), str((live_meta.get("owner") or {}).get("login") or owner_login) if isinstance(live_meta.get("owner"), Mapping) else owner_login) if ok_m else ("", "", owner_login)
                    if not ok_m or not live_def or live_def != default_branch or bname == live_def or bool(live_meta.get("fork")) or int(live_meta.get("forks_count") or 0) > 0 or (live_full and live_full.lower() != repo.lower()):
                        err_msg = lm_err or "repo metadata changed before prune"
                    else:
                        (live_def_br, _, ld_err), (live_prot, _, lp_err), (live_br, _, lb_err) = gh_api(f"repos/{repo}/branches/{url_parse.quote(live_def, safe='')}", timeout=timeout), gh_api(f"repos/{repo}/branches/{url_parse.quote(live_def, safe='')}/protection", timeout=timeout), gh_api(f"repos/{repo}/branches/{url_parse.quote(bname, safe='')}", timeout=timeout)
                        prot_ok = lp_err is None and isinstance(live_prot, Mapping) and isinstance(afp := live_prot.get("allow_force_pushes"), Mapping) and afp.get("enabled") is False and isinstance(adl := live_prot.get("allow_deletions"), Mapping) and adl.get("enabled") is False and isinstance(ea := live_prot.get("enforce_admins"), Mapping) and ea.get("enabled") is True
                        if ld_err is not None or not isinstance(live_def_br, Mapping) or not bool(live_def_br.get("protected")) or not prot_ok or lb_err is not None or not isinstance(live_br, Mapping) or bool(live_br.get("protected")) or str((live_br.get("commit") or {}).get("sha") or "").lower() != exp_sha:
                            err_msg = ld_err or lp_err or lb_err or "default branch lacks non-rewritable protection or branch state changed before prune"
                        else:
                            q_h, q_b = url_parse.quote(f"{live_owner}:{bname}", safe=""), url_parse.quote(bname, safe="")
                            (oh, _, ohe), (ob, _, obe), (live_cmp, _, lc_err) = gh_api(f"repos/{repo}/pulls?state=open&head={q_h}&per_page=1", timeout=timeout), gh_api(f"repos/{repo}/pulls?state=open&base={q_b}&per_page=1", timeout=timeout), gh_api(f"repos/{repo}/compare/{url_parse.quote(live_def, safe='/')}...{exp_sha}", timeout=timeout)
                            err_msg = (ohe or obe or lc_err or "live prune safety recheck failed") if (ohe is not None or obe is not None or lc_err is not None or not isinstance(oh, list) or not isinstance(ob, list) or not isinstance(live_cmp, Mapping)) else ("commit no longer contained in protected default branch" if (live_cmp.get("status") not in {"behind", "identical"} or live_cmp.get("ahead_by") != 0) else ("branch referenced by open PR" if (oh or ob) else prune_branch(repo, bname, exp_sha, timeout, eff_host)))
                (prune_errors.__setitem__(bname, err_msg) if err_msg else pruned.append(bname))
            prune_notes = [*([f"{len(squash_only)} squash-merged retained for manual review"] if squash_only else []), *incomplete]
            prune_msg = (f"pruned {len(pruned)} merged branch(es); {len(prune_errors)} failed" if prune_errors else f"pruned {len(pruned)} confirmed already-merged branch(es)") + (f" ({'; '.join(prune_notes)})" if prune_notes else "")
            _add("orphan_branches", STATUS_FAIL if (prune_errors or closed_err or cmp_errors) else (STATUS_WARN if (incomplete or squash_only) else STATUS_PASS), prune_msg, detail={"repo": repo, "confirmed_merged": conf_names, "squash_merged": squash_only, "pruned": pruned, "prune_errors": prune_errors, "incomplete": incomplete, **scan_meta})
        else:
            st, found = (STATUS_FAIL if (closed_err or cmp_errors) else (STATUS_WARN if (confirmed or squash_only or incomplete) else STATUS_PASS)), (conf_names + squash_only)
            found_summary = f"{len(found)} merged orphan branch(es): {', '.join(found[:5])}" + ("..." if len(found) > 5 else "")
            msg = (f"{found_summary} ({'; '.join(incomplete)})" if incomplete else found_summary) if found else (f"0 confirmed merged orphan branches; scan incomplete: {'; '.join(incomplete)}" if incomplete else "no confirmed already-merged orphan branches")
            _add("orphan_branches", st, msg, detail={"repo": repo, "confirmed_merged": conf_names, "squash_merged": squash_only, "pruned": [], "incomplete": incomplete, **scan_meta}, remediation="Rerun with --fix-orphans (or --prune-merged-branches) to delete ancestor-verified merged branches." if confirmed else None)
    return {"repo": repo, "owner_type": owner_type, "checks": checks, "vars": repo_vars, "vars_error": vars_err}
def _check_branch_protection(gh_api: GhApiFn, repo: str, default_branch: str, *, timeout: float) -> DoctorCheck:
    cname, qbr = f"fleet.repo.{repo}.branch_protection", url_parse.quote(default_branch, safe="")
    prot, st, err = gh_api(f"repos/{repo}/branches/{qbr}/protection", timeout=timeout)
    has_classic, classic_unreadable = (err is None and isinstance(prot, Mapping)), (err is not None or not isinstance(prot, Mapping)) and st != 404
    rules, r_st, r_err = gh_api(f"repos/{repo}/rules/branches/{qbr}", timeout=timeout)
    rules_unreadable = (r_err is not None or not isinstance(rules, list)) and r_st != 404
    active = [r for r in rules if isinstance(r, Mapping)] if (not rules_unreadable and isinstance(rules, list)) else []
    classic_15368 = has_classic and isinstance(rsc := prot.get("required_status_checks"), Mapping) and isinstance(chk := rsc.get("checks"), list) and any(isinstance(c, Mapping) and str(c.get("context") or "") == DEFAULT_GATE_STATUS_CONTEXT and c.get("app_id") == GITHUB_ACTIONS_APP_ID for c in chk)
    ruleset_15368 = any(r.get("type") == "required_status_checks" and isinstance(p := r.get("parameters"), Mapping) and any(isinstance(c, Mapping) and str(c.get("context") or "") == DEFAULT_GATE_STATUS_CONTEXT and c.get("integration_id") == GITHUB_ACTIONS_APP_ID for c in (p.get("required_status_checks") or [])) for r in active)
    deadlock_15368 = classic_15368 or ruleset_15368
    if (classic_unreadable or rules_unreadable) and not deadlock_15368: return DoctorCheck(cname, STATUS_WARN, f"could not inspect {default_branch} branch protection: {(err if classic_unreadable else r_err) or 'invalid response'}", detail={"repo": repo, "default_branch": default_branch, "http_status": st if classic_unreadable else r_st})  # noqa: E701
    if not has_classic and not active: return DoctorCheck(cname, STATUS_FAIL, f"{default_branch} branch is unprotected (HTTP 404)", detail={"repo": repo, "default_branch": default_branch, "protected": False, "http_status": 404}, remediation=f"Run `code-mower doctor --repo {repo} --fix-branch-protection --dry-run` to bootstrap branch protection.")  # noqa: E701
    partial = classic_unreadable or rules_unreadable
    classic_blocks_fp = has_classic and not (isinstance(afp := prot.get("allow_force_pushes"), Mapping) and afp.get("enabled") is True)
    force_push = not (classic_blocks_fp or any(r.get("type") == "non_fast_forward" for r in active))
    issues = [*([f"force pushes enabled on {default_branch}"] if (force_push and not partial) else []), *([f"{DEFAULT_GATE_STATUS_CONTEXT} locked to GitHub Actions (app_id={GITHUB_ACTIONS_APP_ID})"] if deadlock_15368 else [])]
    detail = {"repo": repo, "default_branch": default_branch, "protected": True, "protection_source": "classic+ruleset" if (has_classic and active) else ("ruleset" if active else "classic"), "allow_force_pushes": force_push if not partial else None, "gate_app_id_15368_deadlock": deadlock_15368, "issues": issues, **({"ruleset_error": r_err or "invalid response"} if rules_unreadable else {}), **({"classic_error": err or "invalid response"} if classic_unreadable else {})}
    if issues:
        rem = [*([f"Run `code-mower doctor --repo {repo} --fix-branch-protection` to repair `{DEFAULT_GATE_STATUS_CONTEXT}` binding."] if classic_15368 else []), *([f"Update the active branch ruleset on `{repo}@{default_branch}` to unbind `{DEFAULT_GATE_STATUS_CONTEXT}` from GitHub Actions."] if ruleset_15368 else []), *([f"Manually disable `allow_force_pushes` on `{repo}@{default_branch}` in GitHub branch protection settings."] if (force_push and not partial) else [])]
        return DoctorCheck(cname, STATUS_FAIL, f"{default_branch} branch protection issue(s): {', '.join(issues)}", detail=detail, remediation=" ".join(rem))
    return DoctorCheck(cname, STATUS_PASS, f"{default_branch} branch protection OK", detail=detail)
def _workflow_has_app_secrets(parsed_wf: Any) -> bool:
    seen, stack, found_id, found_key = set(), [parsed_wf], False, False
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            found_id = found_id or bool(_LABELER_APP_ID_RE.search(cur))
            found_key = found_key or bool(_LABELER_APP_KEY_RE.search(cur))
            if found_id and found_key: return True  # noqa: E701
        elif isinstance(cur, (Mapping, list)) and (oid := id(cur)) not in seen:
            seen.add(oid)
            stack.extend(cur.values() if isinstance(cur, Mapping) else cur)
    return False
def _check_repo_credentials(gh_api: GhApiFn, repo: str, *, timeout: float, has_cm_workflows: bool = True, legacy_pat_labeler: bool = False, cloud_zero_workflow: bool = False) -> DoctorCheck:
    cname = f"fleet.credentials.{repo}"
    if not has_cm_workflows:
        if cloud_zero_workflow:
            return DoctorCheck(cname, STATUS_SKIP, "skipped (zero-workflow Cloud Gate repo; no legacy Actions credentials required)", detail={"repo": repo, "mode": "cloud_zero_workflow"})
        return DoctorCheck(cname, STATUS_SKIP, "skipped (no Code Mower workflows found)", detail={"repo": repo, "mode": "not_applicable"})
    raw_secrets, trunc, err = _gh_paginated(gh_api, f"repos/{repo}/actions/secrets", timeout=timeout, item_key="secrets")
    if err is not None or raw_secrets is None: return DoctorCheck(cname, STATUS_WARN, f"could not inspect repository secrets: {err or 'unreadable'}", detail={"repo": repo, "mode": "unreadable", "error": err or "unreadable"})  # noqa: E701
    names = {name for item in raw_secrets if isinstance(item, Mapping) and isinstance(name := item.get("name"), str) and name in CREDENTIAL_SECRET_NAMES}
    org_err: str | None = None
    if not (set(CREDENTIAL_SECRET_NAMES) <= names):
        # Personal repositories have no inherited secrets. Later pages must still succeed.
        org_raw, org_trunc, org_err = _gh_paginated(
            gh_api, f"repos/{repo}/actions/organization-secrets", timeout=timeout,
            item_key="secrets", empty_first_page_statuses=(404, 422),
        )
        if org_err is None and org_raw is not None:
            names.update(n for item in org_raw if isinstance(item, Mapping) and isinstance(n := item.get("name"), str) and n in CREDENTIAL_SECRET_NAMES)
            trunc = trunc or org_trunc
    present, has_id, has_key, has_pat = sorted(names), ("CODE_MOWER_APP_ID" in names), ("CODE_MOWER_APP_PRIVATE_KEY" in names), ("DISPATCH_TOKEN" in names)
    has_app = has_id and has_key
    partial_app = has_id != has_key
    incompatible_labeler = legacy_pat_labeler and has_app and not has_pat
    if (trunc or org_err) and (partial_app or incompatible_labeler or not (has_app or has_pat)):
        return DoctorCheck(cname, STATUS_WARN, f"could not inspect inherited org secrets ({org_err})" if org_err else "repository secrets list truncated; credential readiness incomplete", detail={"repo": repo, "mode": "unreadable" if org_err else "truncated", "present": present})
    if partial_app:
        missing = "CODE_MOWER_APP_PRIVATE_KEY" if has_id else "CODE_MOWER_APP_ID"
        return DoctorCheck(cname, STATUS_FAIL, f"partial GitHub App credential config (missing {missing})", detail={"repo": repo, "mode": "partial_github_app", "present": present, "missing": [missing]}, remediation="Set both CODE_MOWER_APP_ID and CODE_MOWER_APP_PRIVATE_KEY, or remove the partial secret.")
    if incompatible_labeler:
        return DoctorCheck(cname, STATUS_FAIL, "legacy code-mower-agent-pr-labeler.yml requires DISPATCH_TOKEN (only GitHub App secrets configured)", detail={"repo": repo, "mode": "incompatible_legacy_labeler", "present": present}, remediation="Upgrade code-mower-agent-pr-labeler.yml to v1.17.0+ for zero-PAT App support or set DISPATCH_TOKEN.")
    if has_app and has_pat: return DoctorCheck(cname, STATUS_PASS, "labeler credentials ready (mode: both)", detail={"repo": repo, "mode": "both", "present": present})  # noqa: E701
    if has_app: return DoctorCheck(cname, STATUS_PASS, "labeler credentials ready (mode: github_app)", detail={"repo": repo, "mode": "github_app", "present": present, **({"truncated": True} if trunc else {})})  # noqa: E701
    if has_pat: return DoctorCheck(cname, STATUS_PASS, "labeler credentials ready (mode: dispatch_token_pat)", detail={"repo": repo, "mode": "dispatch_token_pat", "present": present, **({"truncated": True} if trunc else {})})  # noqa: E701
    return DoctorCheck(cname, STATUS_FAIL, "missing labeler credentials (set CODE_MOWER_APP_ID + CODE_MOWER_APP_PRIVATE_KEY or DISPATCH_TOKEN)", detail={"repo": repo, "mode": "none", "present": []}, remediation="Configure CODE_MOWER_APP_ID + CODE_MOWER_APP_PRIVATE_KEY (zero-PAT) or legacy DISPATCH_TOKEN.")
def _evaluate_fleet_vars(repo_results: Sequence[Mapping[str, Any]]) -> list[DoctorCheck]:
    valid, failed = [(r["repo"], r["vars"]) for r in repo_results if isinstance(r.get("vars"), Mapping)], {r["repo"]: r.get("vars_error") or "failed" for r in repo_results if r.get("vars") is None}
    checks = [DoctorCheck("fleet.vars.fetch", STATUS_FAIL, f"failed to inspect repo variables for: {', '.join(sorted(failed))}", detail={"errors": failed})] if failed else []
    if not valid: return checks  # noqa: E701
    for var_name in CONSISTENT_REPO_VARS:
        per_repo = {repo: (",".join(sorted({t.strip().lower() for t in (vmap.get(var_name) or "").split(",") if t.strip()})) if var_name == "CODE_MOWER_DECISION_AUTHORITIES" else (vmap.get(var_name) or "").strip().lower()) for repo, vmap in valid}
        st, msg, rem = (STATUS_WARN, f"{var_name} is unset across all inspected repos", None) if (distinct := set(per_repo.values())) == {""} else ((STATUS_PASS, f"{var_name} is consistent across {len(per_repo)} repo(s)", None) if len(distinct) == 1 else (STATUS_FAIL, f"{var_name} diverges across fleet repos", f"Align {var_name} across fleet repos with `gh variable set {var_name} --repo owner/repo`."))
        checks.append(DoctorCheck(f"fleet.vars.{var_name}", st, msg, detail={"values": per_repo}, remediation=rem))
    retired_hits = {repo: [rv for rv in RETIRED_REPO_VARS if rv in vmap] for repo, vmap in valid if any(rv in vmap for rv in RETIRED_REPO_VARS)}
    checks.append(DoctorCheck("fleet.vars.retired", STATUS_FAIL, f"retired repo variable(s) still set: {', '.join(f'{r} ({', '.join(ns)})' for r, ns in retired_hits.items())}", detail={"retired": retired_hits}, remediation="Remove retired variables with `gh variable delete <NAME> --repo owner/repo`.") if retired_hits else DoctorCheck("fleet.vars.retired", STATUS_PASS, "no retired repo variables found", detail={"checked": list(RETIRED_REPO_VARS)}))
    return checks
def _check_agent_rules(rules_check_fn: RulesCheckFn | None, *, env: Mapping[str, str], home: Path | None, cwd: Path | None) -> DoctorCheck:
    try: payload, rc = rules_check_fn() if rules_check_fn is not None else agent_sync_rules.run_sync_rules(check=True, env=env, home=home, cwd=cwd)  # noqa: E701
    except agent_sync_rules.AgentSyncError as exc: return DoctorCheck("fleet.agent_rules", STATUS_FAIL, f"agent rules check failed: {exc.message}", detail={"code": exc.code})  # noqa: E701
    rows, drifted = (rs := [r for r in payload.get("results", []) if isinstance(r, Mapping)]), [f"{r.get('tool')}:{r.get('scope')}" for r in rs if r.get("drifted")]
    if rc != agent_sync_rules.EXIT_OK or drifted:
        return DoctorCheck("fleet.agent_rules", STATUS_FAIL, f"local AI client rules drifted ({', '.join(drifted) or f'exit {rc}'})", detail={"drifted_count": int(payload.get("drifted_count", len(drifted))), "drifted": drifted}, remediation="Run `code-mower agent sync-rules` to update local AI client rules.")
    local_rows, skipped_n = (lr := [r for r in rows if r.get("kind") != "hosted"]), sum(r.get("status") in {"skipped", "blocked_audit_runner"} for r in lr)
    return DoctorCheck("fleet.agent_rules", STATUS_WARN, f"no local AI client rules verified ({skipped_n} skipped)", detail={"drifted_count": 0, "skipped_count": skipped_n}) if (rows and (not local_rows or skipped_n == len(local_rows))) else DoctorCheck("fleet.agent_rules", STATUS_PASS, f"local AI client rules in sync ({len(local_rows) - skipped_n} checked, {skipped_n} skipped)" if skipped_n else "local AI client rules are in sync", detail={"drifted_count": 0, "skipped_count": skipped_n})
_SHARED_VENV_ISSUE_PREFIXES = (
    "runner venv missing or not a Python virtual environment",
    "runner venv executable python binary not found",
    "shared runner venv missing:",
    "code-mower not installed in runner venv:",
    "runner venv version (",
)


def _normalize_fleet_host(raw: object, label: str) -> str:
    if not isinstance(raw, str) or not (cleaned := raw.strip()):
        raise ValueError(f"{label} must not be empty")
    return "local" if cleaned == "local" else runners.validate_host(cleaned)


def _configured_worker_host(*, env: Mapping[str, str], cfg: Mapping[str, Any]) -> str | None:
    if raw_env_wh := str(env.get("CODE_MOWER_FLEET_WORKER_HOST") or "").strip():
        return _normalize_fleet_host(raw_env_wh, "CODE_MOWER_FLEET_WORKER_HOST")
    if (raw_cfg_wh := cfg.get("worker_host")) is not None:
        return _normalize_fleet_host(raw_cfg_wh, "fleet.json worker_host")
    return None


def _resolve_fleet_hosts(
    *,
    worker_host: str | None,
    runners_host: str | None,
    skip_worker: bool = False,
    env: Mapping[str, str],
    cfg: Mapping[str, Any],
) -> tuple[str | None, str | None, bool]:
    eff_runners = (
        runners_host
        if runners_host is not None
        else (str(env.get("CODE_MOWER_FLEET_RUNNERS_HOST") or cfg.get("runners_host") or "").strip() or None)
    )
    if skip_worker:
        return eff_runners, None, False
    if worker_host is not None:
        return eff_runners, _normalize_fleet_host(worker_host, "worker_host"), True
    if (cfg_wh := _configured_worker_host(env=env, cfg=cfg)) is not None:
        return eff_runners, cfg_wh, True
    return eff_runners, eff_runners, False


def _probe_runners(runners_host: str | None, *, target_ver: str, timeout: float, offline: bool, runner_status_fn: RunnerStatusFn | None, env: Mapping[str, str], home: Path | None) -> tuple[DoctorCheck, Mapping[str, Any] | None]:
    if not runners_host or (offline and runners_host != "local"): return DoctorCheck("fleet.runners", STATUS_SKIP, f"skipped remote runner host {runners_host} in --offline mode" if (runners_host and offline) else "skipped (no legacy --runners-host configured)"), None  # noqa: E701
    try:
        host = "local" if runners_host == "local" else runners.validate_host(runners_host)
        payload = runner_status_fn(host, target_ver, timeout) if runner_status_fn is not None else _default_runner_status(host, target_ver, timeout, env=env, home=home)
    except runners.RunnerError as exc:
        return DoctorCheck("fleet.runners", STATUS_FAIL, str(exc), detail={"host": runners_host}), None
    if not isinstance(payload, Mapping) or payload.get("ok") is not True or payload.get("error"):
        err_msg = (payload.get("error") or "probe did not report ok=true") if isinstance(payload, Mapping) else "invalid probe payload"
        return DoctorCheck("fleet.runners", STATUS_FAIL, f"runner host {host} probe failed: {err_msg}", detail={"host": host}), (payload if isinstance(payload, Mapping) else None)
    raw_count, raw_runners, raw_issues, raw_sc, raw_healthy = (
        payload.get("runner_count"), payload.get("runners"), payload.get("issues"),
        payload.get("session_create_plists"), payload.get("healthy"),
    )
    raw_action, raw_host, raw_schema = payload.get("action"), payload.get("host"), payload.get("schema_version")
    if (
        not isinstance(raw_runners, list)
        or not all(isinstance(r, Mapping) for r in raw_runners)
        or not isinstance(raw_count, int)
        or isinstance(raw_count, bool)
        or raw_count != len(raw_runners)
        or (raw_issues is not None and not isinstance(raw_issues, list))
        or (raw_sc is not None and not isinstance(raw_sc, list))
        or (raw_healthy is not None and not isinstance(raw_healthy, bool))
        or (raw_action is not None and raw_action != "status")
        or (raw_host is not None and raw_host != host)
        or (raw_schema is not None and raw_schema != runners.SCHEMA_VERSION)
    ):
        return DoctorCheck("fleet.runners", STATUS_FAIL, f"runner host {host} returned malformed status payload", detail={"host": host}), payload
    if raw_count == 0:
        if (
            raw_action == "status"
            and raw_host == host
            and raw_schema == runners.SCHEMA_VERSION
            and payload.get("strict_discovery") is True
            and isinstance(raw_issues, list)
            and isinstance(raw_sc, list)
            and not raw_sc
            and isinstance(raw_healthy, bool)
            and all(isinstance(it, str) and it.startswith(_SHARED_VENV_ISSUE_PREFIXES) for it in raw_issues)
            and raw_healthy == (not raw_issues)
        ):
            return DoctorCheck("fleet.runners", STATUS_SKIP, f"skipped (0 legacy Actions runners registered on {host})", detail={"host": host, "runner_count": 0}), payload
        return DoctorCheck("fleet.runners", STATUS_FAIL, f"runner host {host} reported contradictory or failing zero-runner status", detail={"host": host, "runner_count": 0, "issues": list(raw_issues or ())}), payload
    venv_ver, issues = _norm_ver(payload.get("venv_version")), list(payload.get("issues") or [])
    drifted = [f"{r.get('name', 'runner')}={rv}" for r in (payload.get("runners") or []) if isinstance(r, Mapping) and (rv := _norm_ver(r.get("venv_version"))) and not _vers_equal(rv, target_ver)]
    if not venv_ver or not _vers_equal(venv_ver, target_ver) or drifted:
        return DoctorCheck("fleet.runners", STATUS_FAIL, f"runner host {host} " + (f"venv version ({venv_ver or 'missing'}) != v{target_ver}" if (not venv_ver or not _vers_equal(venv_ver, target_ver)) else f"per-runner drift: {', '.join(drifted)}"), detail={"host": host, "venv_version": venv_ver, "target_version": target_ver, "drifted_runners": drifted, "issues": issues}, remediation=f"Run `code-mower runners upgrade{' --host ' + host if host != 'local' else ''} --target {target_ver}`."), payload
    non_cli = [str(i) for i in issues if "differs from CLI version" not in str(i)]
    chk = DoctorCheck("fleet.runners", STATUS_FAIL, f"runner host {host} reported {len(non_cli) or 1} issue(s)", detail={"host": host, "venv_version": venv_ver, "issues": non_cli or issues}) if (non_cli or (payload.get("healthy") is False and not issues)) else DoctorCheck("fleet.runners", STATUS_PASS, f"runner host {host} healthy at v{venv_ver} ({payload.get('runner_count', 0)} runner(s))", detail={"host": host, "venv_version": venv_ver, "runner_count": payload.get("runner_count", 0)})
    return chk, payload
def _check_runners(runners_host: str | None, *, target_ver: str, timeout: float, offline: bool, runner_status_fn: RunnerStatusFn | None, env: Mapping[str, str], home: Path | None) -> DoctorCheck:
    return _probe_runners(runners_host, target_ver=target_ver, timeout=timeout, offline=offline, runner_status_fn=runner_status_fn, env=env, home=home)[0]
def _parse_expiry_timestamp(raw: str) -> datetime | None:
    if not isinstance(raw, str): return None  # noqa: E701
    cleaned = raw.strip(" \t")
    if not cleaned: return None  # noqa: E701
    if _EPOCH_MS_RE.fullmatch(cleaned):
        with suppress(ValueError, OverflowError, OSError): return datetime.fromtimestamp(int(cleaned) / 1000.0, tz=timezone.utc)  # noqa: E701
        return None
    if _EPOCH_S_RE.fullmatch(cleaned):
        with suppress(ValueError, OverflowError, OSError): return datetime.fromtimestamp(int(cleaned), tz=timezone.utc)  # noqa: E701
        return None
    if _ISO_DATE_RE.fullmatch(cleaned):
        with suppress(ValueError):
            d = date.fromisoformat(cleaned)
            return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        return None
    if _ISO_DATETIME_RE.fullmatch(cleaned):
        with suppress(ValueError, OverflowError):
            dt = datetime.fromisoformat(cleaned)
            if dt.tzinfo is not None and (off := dt.utcoffset()) is not None and _MIN_UTC_OFFSET <= off <= _MAX_UTC_OFFSET:
                return dt.astimezone(timezone.utc)
    return None
def _read_runner_shared_env_key(path: Path, key: str) -> str | None:
    try: fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))  # noqa: E701
    except OSError: return None  # noqa: E701
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_CONFIG_BYTES:
            os.close(fd)
            return None
        found: str | None = None
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#"): continue  # noqa: E701
                if line.startswith("export") and len(line) > 6 and line[6] in (" ", "\t"): line = line[6:].lstrip(" \t")  # noqa: E701
                if "=" not in line: continue  # noqa: E701
                k, v = line.split("=", 1)
                if k.strip() != key: continue  # noqa: E701
                val = v.strip()
                if val and val[0] in ("'", '"'):
                    end_q = val.find(val[0], 1)
                    if end_q != -1 and (not (tail := val[end_q + 1:].strip()) or tail.startswith("#")): val = val[1:end_q].strip()  # noqa: E701
                else: val = re.split(r"[ \t]+#", val, maxsplit=1)[0].strip()  # noqa: E701
                found = val or None
        return found
    except (OSError, UnicodeDecodeError):
        if fd >= 0:
            with suppress(OSError): os.close(fd)  # noqa: E701
        return None
def _check_claude_oauth_expiry(*, runners_status: Mapping[str, Any] | None = None, runners_host: str | None = None, worker_host: str | None = None, offline: bool = False, env: Mapping[str, str] | None = None, home: Path | None = None, now: datetime | None = None) -> DoctorCheck:
    eff_env = os.environ if env is None else env
    source: str | None = None
    raw_val: Any = None
    if runners_host is None and runners_status is None and worker_host not in {None, "local"}:
        return DoctorCheck("fleet.claude_oauth_expiry", STATUS_SKIP, f"skipped (remote worker host {worker_host} does not expose legacy runner-shared.env OAuth expiry)", detail={"source": None, "host": worker_host})
    is_remote = bool(runners_host and runners_host != "local") or (isinstance(runners_status, Mapping) and bool(runners_status.get("host")) and runners_status.get("host") != "local")
    if is_remote:
        host_label = str((runners_status.get("host") if isinstance(runners_status, Mapping) else None) or runners_host or "remote")
        if offline:
            return DoctorCheck("fleet.claude_oauth_expiry", STATUS_SKIP, f"skipped remote runner host {host_label} OAuth expiry in --offline mode", detail={"source": None, "host": host_label})
        if isinstance(runners_status, Mapping) and (rs_val := runners_status.get("claude_oauth_expires_at")) is not None and (not isinstance(rs_val, str) or rs_val.strip()):
            source, raw_val = "runners_status", (str(rs_val) if (isinstance(rs_val, int) and not isinstance(rs_val, bool)) else rs_val)
        elif not isinstance(runners_status, Mapping) or runners_status.get("ok") is False:
            err = str(runners_status.get("error") if isinstance(runners_status, Mapping) else "runner status unavailable")
            return DoctorCheck("fleet.claude_oauth_expiry", STATUS_WARN, f"could not verify remote runner {host_label} OAuth expiry ({err})", detail={"source": "runners_status", "host": host_label, "error": err})
        else:
            return DoctorCheck("fleet.claude_oauth_expiry", STATUS_SKIP, f"remote runner status did not report {CLAUDE_OAUTH_EXPIRY_ENV} for {host_label}", detail={"source": None, "host": host_label})
    elif isinstance(runners_status, Mapping) and (rs_val := runners_status.get("claude_oauth_expires_at")) is not None and (not isinstance(rs_val, str) or rs_val.strip()):
        source, raw_val = "runners_status", (str(rs_val) if (isinstance(rs_val, int) and not isinstance(rs_val, bool)) else rs_val)
    elif (file_val := _read_runner_shared_env_key(_default_config_dir(env=eff_env, home=home) / "runner-shared.env", CLAUDE_OAUTH_EXPIRY_ENV)) is not None:
        source, raw_val = "runner_shared_env", file_val
    elif isinstance(env_val := eff_env.get(CLAUDE_OAUTH_EXPIRY_ENV), str) and env_val.strip():
        source, raw_val = "env", env_val
    if source is None:
        return DoctorCheck("fleet.claude_oauth_expiry", STATUS_SKIP, f"{CLAUDE_OAUTH_EXPIRY_ENV} not configured", detail={"source": None})
    expires_at = _parse_expiry_timestamp(raw_val) if isinstance(raw_val, str) else None
    if expires_at is None:
        return DoctorCheck("fleet.claude_oauth_expiry", STATUS_FAIL, f"{CLAUDE_OAUTH_EXPIRY_ENV} has an unparseable timestamp (source: {source})", detail={"source": source}, remediation=f"Set {CLAUDE_OAUTH_EXPIRY_ENV} to an epoch ms/s integer or ISO-8601 UTC date/timestamp.")
    now_utc = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc)
    delta_s = (expires_at - now_utc).total_seconds()
    iso_utc = expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    if delta_s <= 0:
        days_rem = min(0, math.floor(delta_s / 86400))
        return DoctorCheck("fleet.claude_oauth_expiry", STATUS_FAIL, f"Claude OAuth token expired on {iso_utc}; refresh immediately", detail={"source": source, "expires_at": iso_utc, "days_remaining": days_rem}, remediation="Refresh the Claude OAuth token and update CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT.")
    days_rem = math.ceil(delta_s / 86400)
    detail = {"source": source, "expires_at": iso_utc, "days_remaining": days_rem}
    if delta_s <= CLAUDE_OAUTH_WARN_DAYS * 86400:
        return DoctorCheck("fleet.claude_oauth_expiry", STATUS_WARN, f"Claude OAuth token expires in {days_rem} days; refresh before expiry ({iso_utc})", detail=detail, remediation="Refresh the Claude OAuth token before expiry and update CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT.")
    return DoctorCheck("fleet.claude_oauth_expiry", STATUS_PASS, f"Claude OAuth token valid (expires in {days_rem} days on {iso_utc})", detail=detail)
def _perm_satisfies(perms: Mapping[str, str], scope: str, needed: str) -> bool:
    return _PERM_RANK.get(perms.get(scope, ""), 0) >= _PERM_RANK[needed]
def _norm_perms(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, Mapping): return None  # noqa: E701
    return {k.lower(): v.lower() for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}
def _check_cloud_gate_app_permissions(gh_api: GhApiFn, *, app_slug: Any, profile: str | None, repos: Sequence[str], timeout: float, gh_host: str = "github.com", owner_types: Mapping[str, str] | None = None) -> DoctorCheck:
    cname = "fleet.cloud_gate.app_permissions"
    try: slug = _validate_app_slug(app_slug)  # noqa: E701
    except ValueError as exc: return DoctorCheck(cname, STATUS_FAIL, str(exc), detail={"profile": profile})  # noqa: E701
    settings_url = f"https://{gh_host}/settings/apps/{slug}/permissions"
    app_payload, _, app_err = gh_api(f"apps/{url_parse.quote(slug, safe='')}", timeout=timeout)
    app_id = app_payload.get("id") if (app_err is None and isinstance(app_payload, Mapping) and isinstance(app_payload.get("id"), int) and not isinstance(app_payload.get("id"), bool)) else None
    app_perms = _norm_perms(app_payload.get("permissions")) if (app_err is None and isinstance(app_payload, Mapping)) else None
    if app_err is None and app_perms is None: app_err = "missing permissions in app payload"  # noqa: E701
    seen_owners: dict[str, str] = {}
    for r in repos:
        if "/" in r: seen_owners.setdefault(r.split("/", 1)[0].lower(), r.split("/", 1)[0])  # noqa: E701
    org_installations: dict[str, dict[str, str]] = {}
    org_unverified: dict[str, str] = {}
    org_suspended: list[str] = []
    personal_owners: list[str] = []
    for owner_lo, owner in seen_owners.items():
        if (owner_types or {}).get(owner_lo) == "user":
            personal_owners.append(owner)
            continue
        ep = f"orgs/{url_parse.quote(owner, safe='')}/installations"
        p1, st1, e1 = gh_api(f"{ep}?per_page=100&page=1", timeout=timeout)
        if e1 is not None or not isinstance(p1, Mapping) or not isinstance(batch := p1.get("installations"), list):
            org_unverified[owner] = e1 or (f"HTTP {st1}" if st1 is not None else "unexpected API payload shape")
            continue
        insts: list[Any] | None = list(batch)
        page, truncated = 1, False
        while len(batch) == 100 and page < MAX_API_PAGES:
            page += 1
            pp, _, pe = gh_api(f"{ep}?per_page=100&page={page}", timeout=timeout)
            if pe is not None or not isinstance(pp, Mapping) or not isinstance(batch := pp.get("installations"), list):
                org_unverified[owner], insts = pe or "unexpected API payload shape", None
                break
            insts.extend(batch)
        else:
            if len(batch) == 100: truncated = True  # noqa: E701
        if insts is None: continue  # noqa: E701
        matched = next((i for i in insts if isinstance(i, Mapping) and (str(i.get("app_slug") or "").strip().lower() == slug.lower() or (app_id is not None and isinstance(i.get("app_id"), int) and not isinstance(i.get("app_id"), bool) and i.get("app_id") == app_id))), None)
        if matched is None: org_unverified[owner] = "installations list truncated" if truncated else f"app '{slug}' not installed"  # noqa: E701
        else:
            if bool(matched.get("suspended_at")): org_suspended.append(owner)  # noqa: E701
            if (ip := _norm_perms(matched.get("permissions"))) is None: org_unverified[owner] = "missing permissions in installation payload"  # noqa: E701
            else: org_installations[owner] = ip  # noqa: E701
            repo_sel = str(matched.get("repository_selection") or "").strip().lower()
            if owner not in org_unverified and repo_sel != "all":
                org_unverified[owner] = "repository_selection=selected (repo coverage not verifiable via org metadata)" if repo_sel == "selected" else "repository_selection unspecified (repo coverage not verifiable)"
    sources: list[dict[str, str]] = [*([] if app_perms is None else [app_perms]), *org_installations.values()]
    if org_suspended and not sources:
        return DoctorCheck(cname, STATUS_FAIL, f"GitHub App '{slug}' installation is suspended on org(s): {', '.join(sorted(org_suspended))}", detail={"app_slug": slug, "profile": profile, "suspended_orgs": sorted(org_suspended), **({"org_errors": org_unverified} if org_unverified else {})}, remediation=f"Unsuspend GitHub App '{slug}' in organization installation settings (https://{gh_host}/organizations/{sorted(org_suspended)[0]}/settings/installations).")
    if not sources:
        return DoctorCheck(cname, STATUS_WARN, f"could not inspect GitHub App '{slug}' permissions ({app_err or 'unavailable'})", detail={"app_slug": slug, "profile": profile, "error": app_err or "unavailable", **({"org_errors": org_unverified} if org_unverified else {})}, remediation=f"Verify --gate-app-slug or check GitHub App permissions at {settings_url}.")
    prof_key = (profile or "").strip().lower()
    req_map = CLOUD_GATE_PROFILES[prof_key].required_permissions if prof_key in CLOUD_GATE_PROFILES else CLOUD_GATE_PROFILES["active"].required_permissions
    req_pairs = tuple((s, req_map[s]) for s in _GATE_SCOPE_ORDER if s in req_map)
    effective = {s: min((src.get(s, "") for src in sources), key=lambda lvl: _PERM_RANK.get(lvl, 0)) for s in _GATE_SCOPE_ORDER}
    missing_req = [f"{s}:{n}" for s, n in req_pairs if not _perm_satisfies(effective, s, n)]
    org_lagging = {org: [f"{s}:{n}" for s, n in req_pairs if not _perm_satisfies(p, s, n)] for org, p in org_installations.items() if any(not _perm_satisfies(p, s, n) for s, n in req_pairs)}
    src_label = "app+org_installations" if (app_perms is not None and org_installations) else ("app" if app_perms is not None else "org_installations")
    detail: dict[str, Any] = {"app_slug": slug, "profile": profile, "source": src_label, "permissions": {s: effective[s] or None for s in _GATE_SCOPE_ORDER}, "missing": missing_req, **({"org_permissions": {o: {s: p.get(s) for s in _GATE_SCOPE_ORDER} for o, p in org_installations.items()}} if org_installations else {}), **({"suspended_orgs": sorted(org_suspended)} if org_suspended else {}), **({"org_errors": org_unverified} if org_unverified else {}), **({"personal_owners": personal_owners} if personal_owners else {})}
    org_note = f" (org installation lagging: {', '.join(sorted(org_lagging))})" if org_lagging else ""
    unv_note = f" (unverified org(s): {', '.join(f'{o}: {e}' for o, e in sorted(org_unverified.items()))})" if org_unverified else ""
    if org_suspended:
        miss_note = f"; also missing {', '.join(missing_req)}" if missing_req else ""
        return DoctorCheck(cname, STATUS_FAIL, f"GitHub App '{slug}' installation is suspended on org(s): {', '.join(sorted(org_suspended))}{miss_note}", detail=detail, remediation=f"Unsuspend GitHub App '{slug}' in organization installation settings (https://{gh_host}/organizations/{sorted(org_suspended)[0]}/settings/installations).")
    if missing_req:
        lbl = prof_key or "unknown"
        return DoctorCheck(cname, STATUS_FAIL, f"GitHub App '{slug}' missing required permission(s) for {lbl}: {', '.join(missing_req)}{org_note}{unv_note}", detail=detail, remediation=f"Grant {', '.join(missing_req)} in GitHub App settings ({settings_url}) and approve updated permissions on installed organizations.")
    pr_ops_missing = [s for s in ("issues", "pull_requests") if not _perm_satisfies(effective, s, "write")]
    if prof_key != "shadow" and pr_ops_missing:
        missing_pr_ops = [f"{s}:write" for s in pr_ops_missing]
        lag_i = [o for o, p in org_installations.items() if any(not _perm_satisfies(p, s, "write") for s in pr_ops_missing)]
        lag_note = f" (org installation lagging: {', '.join(sorted(lag_i))})" if lag_i else ""
        miss_csv = ", ".join(missing_pr_ops)
        cur_csv = ", ".join(f"{s}:{effective[s] or 'none'}" for s in pr_ops_missing)
        return DoctorCheck(cname, STATUS_WARN, f"GitHub App '{slug}' lacks {miss_csv} (current: {cur_csv}); {miss_csv} {'are' if len(missing_pr_ops) > 1 else 'is'} required before activating active_pr_ops{lag_note}{unv_note}", detail={**detail, "missing_for_active_pr_ops": missing_pr_ops}, remediation=f"Grant {miss_csv} in GitHub App settings ({settings_url}) and approve updated permissions on installed organizations before activating active_pr_ops.")
    if org_unverified or personal_owners:
        notes = [*([f"unverified org(s): {', '.join(f'{o}: {e}' for o, e in sorted(org_unverified.items()))}"] if org_unverified else []), *([f"personal owner(s) not verifiable via user PAT: {', '.join(personal_owners)}"] if personal_owners else [])]
        rems = [*([f"Verify org installation permissions at {settings_url}."] if org_unverified else []), *([f"Confirm personal installation acceptance at https://{gh_host}/settings/installations."] if personal_owners else [])]
        return DoctorCheck(cname, STATUS_WARN, f"GitHub App '{slug}' manifest permissions OK (profile={profile or 'unknown'}), but installation verification incomplete ({'; '.join(notes)})", detail=detail, remediation=" ".join(rems))
    granted_summary = ", ".join(f"{s}:{effective[s]}" for s, _ in req_pairs)
    return DoctorCheck(cname, STATUS_PASS, f"GitHub App '{slug}' permissions OK ({granted_summary}; profile={profile or 'unknown'})", detail=detail)
def _probe_cloud_gate_health(cloud_gate_url: str | None, *, timeout: float, offline: bool, http_probe: HttpProbeFn) -> tuple[list[DoctorCheck], str | None, bool, Mapping[str, Any] | None]:
    if not cloud_gate_url or offline: return [DoctorCheck("fleet.cloud_gate", STATUS_SKIP, "skipped Hosted Cloud Gate probe in --offline mode" if (cloud_gate_url and offline) else "skipped (pass --cloud-gate-url to probe Hosted Cloud Gate)")], None, False, None  # noqa: E701
    try: base_url = _validate_cloud_gate_url(cloud_gate_url)  # noqa: E701
    except ValueError as exc: return [DoctorCheck("fleet.cloud_gate", STATUS_FAIL, str(exc))], None, False, None  # noqa: E701
    checks: list[DoctorCheck] = []
    readyz_profile, readyz_worker_pool = None, None
    for path in ("livez", "readyz"):
        code, body, err = http_probe(url := f"{base_url}/{path}", timeout)
        parsed = _json_or_none(body)
        valid_schema = isinstance(parsed, Mapping) and parsed.get("schema") == CLOUD_GATE_HEALTH_SCHEMA
        raw_prof = parsed.get("profile") if valid_schema else None
        prof = raw_prof.strip() if isinstance(raw_prof, str) and raw_prof.strip() else None
        if path == "readyz":
            readyz_profile = prof
            if valid_schema and isinstance(wp := parsed.get("worker_pool"), Mapping): readyz_worker_pool = wp  # noqa: E701
        healthy = err is None and code == 200 and valid_schema and str(parsed.get("status") or "").strip().lower() == "ok" and not parsed.get("owner_action")
        det = {"url": url, "http_status": code, **({"profile": prof} if prof else {})}
        prof_note = f", profile={prof}" if prof else ""
        checks.append(DoctorCheck(f"fleet.cloud_gate.{path}", STATUS_PASS, f"/{path} healthy (HTTP 200{prof_note})", detail=det) if healthy else DoctorCheck(f"fleet.cloud_gate.{path}", STATUS_FAIL, f"/{path} unhealthy ({err or (f'HTTP {code}' if code != 200 else ('invalid Cloud Gate health payload' if not valid_schema else f'status={parsed.get("status") or "unhealthy"}'))}{prof_note})", detail=det))
    return checks, readyz_profile, True, readyz_worker_pool
def _check_cloud_gate(cloud_gate_url: str | None, *, timeout: float, offline: bool, http_probe: HttpProbeFn, gh_api: GhApiFn | None = None, gate_app_slug: Any = DEFAULT_GATE_APP_SLUG, repos: Sequence[str] = (), gh_host: str = "github.com", owner_types: Mapping[str, str] | None = None) -> list[DoctorCheck]:
    checks, readyz_profile, probed, _ = _probe_cloud_gate_health(cloud_gate_url, timeout=timeout, offline=offline, http_probe=http_probe)
    if probed and gh_api is not None:
        checks.append(_check_cloud_gate_app_permissions(gh_api, app_slug=gate_app_slug, profile=readyz_profile, repos=repos, timeout=timeout, gh_host=gh_host, owner_types=owner_types))
    return checks
def _check_worker_fleet(*, worker_pool: Mapping[str, Any] | None, worker_enabled: bool, runners_host: str | None, explicit_worker_host: bool = False, target_ver: str, timeout: float, offline: bool, skip_smoke: bool, worker_status_fn: WorkerProbeFn | None, worker_smoke_fn: WorkerProbeFn | None, env: Mapping[str, str], home: Path | None) -> list[DoctorCheck]:
    remote_host = None if runners_host in {None, "local"} else runners_host
    base_home = home if home is not None else (Path(h) if (h := str(env.get("HOME") or "").strip()) else None)
    has_local_plist = bool(runners_host in {None, "local"} and base_home is not None and (base_home / worker_service.DEFAULT_PLIST_REL).is_file())
    if worker_pool is None and not worker_enabled and not has_local_plist and not explicit_worker_host:
        return [DoctorCheck("fleet.worker_online", STATUS_SKIP, "skipped (worker mode not enabled)"), DoctorCheck("fleet.worker_version", STATUS_SKIP, "skipped (worker mode not enabled)")]
    safe_env = {k: v for k, v in env.items() if k != worker.WORKER_TOKEN_ENV_KEY}
    def _safe_run(*a: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
        raw_e = kw.get("env")
        kw["env"] = dict(safe_env) if raw_e is None else {k: v for k, v in raw_e.items() if k != worker.WORKER_TOKEN_ENV_KEY}
        return subprocess.run(*a, **kw)
    out: list[DoctorCheck] = []
    if worker_pool is not None:
        raw_on = worker_pool.get("online_workers")
        workers_list = [w for w in (worker_pool.get("workers") or ()) if isinstance(w, Mapping)] if isinstance(worker_pool.get("workers"), list) else []
        online = raw_on if (isinstance(raw_on, int) and not isinstance(raw_on, bool)) else sum(1 for w in workers_list if str(w.get("status") or "").lower() == "online")
        out.append(DoctorCheck("fleet.worker_online", STATUS_PASS, f"{online} audit worker(s) online", detail={"source": "readyz", "online_workers": online}) if online >= 1 else DoctorCheck("fleet.worker_online", STATUS_FAIL, "0 audit workers online", detail={"source": "readyz", "online_workers": online}, remediation="Install or restart the worker daemon with `code-mower worker init --apply` or `code-mower worker service restart`."))
        raw_vers = worker_pool.get("versions")
        vers = [v.strip() if isinstance(v, str) and v.strip() else "" for v in (raw_vers.keys() if isinstance(raw_vers, Mapping) else raw_vers)] if isinstance(raw_vers, (list, Mapping)) else [w.get("version") if isinstance(w.get("version"), str) and w.get("version").strip() else "" for w in workers_list if str(w.get("status") or "").lower() == "online"]
        if not vers:
            out.append(DoctorCheck("fleet.worker_version", STATUS_FAIL, "no online worker versions reported", detail={"source": "readyz", "target_version": target_ver, "versions": []}))
        else:
            safe_vers = [nv if (nv := _norm_ver(v)) else "<invalid>" for v in vers]
            drifted = [sv for sv in safe_vers if sv == "<invalid>" or not _vers_equal(sv, target_ver)]
            out.append(DoctorCheck("fleet.worker_version", STATUS_FAIL, f"worker version drift vs v{target_ver}: {', '.join(drifted)}", detail={"source": "readyz", "target_version": target_ver, "versions": safe_vers, "drifted": drifted}, remediation="Run `code-mower worker self-update --apply` on the worker host.") if drifted else DoctorCheck("fleet.worker_version", STATUS_PASS, f"worker version aligned at v{target_ver}", detail={"source": "readyz", "target_version": target_ver, "versions": safe_vers}))
    if worker_pool is None or explicit_worker_host:
        if offline and remote_host is not None:
            out.extend([DoctorCheck("fleet.worker_host", STATUS_SKIP, f"skipped remote worker host {remote_host} in --offline mode")] if worker_pool is not None else [DoctorCheck("fleet.worker_online", STATUS_SKIP, f"skipped remote worker host {remote_host} in --offline mode"), DoctorCheck("fleet.worker_version", STATUS_SKIP, f"skipped remote worker host {remote_host} in --offline mode")])
        else:
            try:
                st = worker_status_fn(remote_host, timeout) if worker_status_fn is not None else worker_service.run_worker_service_status(host=remote_host, run=_safe_run, env=safe_env, home=home)
            except (worker_service.WorkerServiceError, runners.RunnerError) as exc:
                st = {"ok": False, "healthy": False, "error": str(exc)}
            host_lbl = remote_host or "local"
            ok_svc = st.get("ok") is True and st.get("healthy") is True and st.get("running") is True
            svc_reason = st.get("error") or "; ".join(st.get("issues") or ()) or ("runtime status unverified (running!=true)" if st.get("running") is not True else "not running")
            w_ver = _norm_ver(st.get("version")) if isinstance(st.get("version"), str) else None
            ver_ok = bool(w_ver and _vers_equal(w_ver, target_ver))
            if worker_pool is None:
                out.append(DoctorCheck("fleet.worker_online", STATUS_PASS, f"worker service healthy on {host_lbl}", detail={"source": "service_status", "host": host_lbl}) if ok_svc else DoctorCheck("fleet.worker_online", STATUS_FAIL, f"worker service unhealthy on {host_lbl}: {svc_reason}", detail={"source": "service_status", "host": host_lbl}, remediation="Run `code-mower worker service status` or `code-mower worker init --apply`."))
                out.append(DoctorCheck("fleet.worker_version", STATUS_PASS, f"worker version aligned at v{w_ver}", detail={"source": "service_status", "host": host_lbl, "version": w_ver}) if ver_ok else DoctorCheck("fleet.worker_version", STATUS_FAIL, f"worker version ({w_ver or 'unknown'}) != v{target_ver}", detail={"source": "service_status", "host": host_lbl, "version": w_ver, "target_version": target_ver}, remediation="Run `code-mower worker self-update --apply` on the worker host."))
            else:
                out.append(DoctorCheck("fleet.worker_host", STATUS_PASS, f"worker host {host_lbl} healthy at v{w_ver}", detail={"source": "service_status", "host": host_lbl, "version": w_ver}) if (ok_svc and ver_ok) else DoctorCheck("fleet.worker_host", STATUS_FAIL, f"worker host {host_lbl} unhealthy or drifted ({svc_reason if not ok_svc else f'v{w_ver or "unknown"} != v{target_ver}'})", detail={"source": "service_status", "host": host_lbl, "version": w_ver, "target_version": target_ver}, remediation="Run `code-mower worker service status` or `code-mower worker self-update --apply` on the worker host."))
    if skip_smoke or offline:
        out.append(DoctorCheck("fleet.worker_smoke", STATUS_SKIP, "skipped (--skip-smoke)" if skip_smoke else "skipped in --offline mode"))
    elif worker_smoke_fn is None and remote_host is None and not has_local_plist and not (base_home is not None and (base_home / worker.DEFAULT_WORKER_ENV_REL).is_file()):
        out.append(DoctorCheck("fleet.worker_smoke", STATUS_SKIP, "skipped (no local worker.env or --worker-host configured)"))
    else:
        try:
            smoke_timeout = min(runners.MAX_SMOKE_TIMEOUT, max(timeout, runners.DEFAULT_SMOKE_TIMEOUT))
            sm = worker_smoke_fn(remote_host, smoke_timeout) if worker_smoke_fn is not None else worker_service.run_worker_smoke(host=remote_host, timeout=smoke_timeout, run=(_safe_run if remote_host is not None else None), env=safe_env, home=home)
        except (worker_service.WorkerServiceError, runners.RunnerError) as exc:
            out.append(DoctorCheck("fleet.worker_smoke", STATUS_FAIL, f"worker smoke failed: {exc}"))
        else:
            lanes_map = {str(c.get("provider")): str(c.get("status") or ("ok" if c.get("ok") else "failed")) for c in (sm.get("checks") or ()) if isinstance(c, Mapping) and c.get("provider")}
            summary_txt = ", ".join(f"{k}:{v}" for k, v in lanes_map.items()) or str(sm.get("status") or "unknown")
            out.append(DoctorCheck("fleet.worker_smoke", STATUS_PASS, f"worker smoke passed ({summary_txt})", detail={"lanes": lanes_map}) if sm.get("ok") is True else DoctorCheck("fleet.worker_smoke", STATUS_FAIL, f"worker smoke failed ({summary_txt})", detail={"lanes": lanes_map}, remediation="Run `code-mower worker smoke` to diagnose failing provider lanes."))
    return out
def run_fleet_doctor(*, fleet_repos: Sequence[str] | str | None = None, fleet_config: Path | None = None, prune_merged_branches: bool = False, runners_host: str | None = None, worker_host: str | None = None, skip_worker: bool = False, cloud_gate_url: str | None = None, gate_app_slug: str | None = None, target_version: str | None = None, offline: bool = False, skip_smoke: bool = False, timeout: float = DEFAULT_TIMEOUT, gh_api: GhApiFn | None = None, http_probe: HttpProbeFn | None = None, pypi_fetcher: Callable[[float], str] | None = None, rules_check_fn: RulesCheckFn | None = None, runner_status_fn: RunnerStatusFn | None = None, prune_branch_fn: PruneBranchFn | None = None, worker_status_fn: WorkerProbeFn | None = None, worker_smoke_fn: WorkerProbeFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: Path | None = None) -> FleetReport:
    started, eff_env, eff_http, gh_host = time.monotonic(), (os.environ if env is None else env), (_default_http_probe if http_probe is None else http_probe), runners.validate_host(str((os.environ if env is None else env).get("GH_HOST") or "github.com").strip() or "github.com")
    eff_gh, upstream_gh, eff_prune_fn = ((lambda ep, *, method="GET", timeout=DEFAULT_TIMEOUT: _default_gh_api(ep, method=method, timeout=timeout, hostname=gh_host, env=eff_env)) if gh_api is None else gh_api), ((lambda ep, *, method="GET", timeout=DEFAULT_TIMEOUT: _default_gh_api(ep, method=method, timeout=timeout, hostname="github.com", env={**eff_env, "GH_HOST": "github.com"})) if gh_api is None else gh_api), ((lambda r, b, s, t, h: _default_prune_branch(r, b, s, t, h, env=eff_env)) if prune_branch_fn is None else prune_branch_fn)
    if not math.isfinite(timeout) or timeout <= 0 or timeout > MAX_TIMEOUT or (offline and prune_merged_branches):
        raise ValueError("--prune-merged-branches / --fix-orphans cannot be combined with --offline" if (offline and prune_merged_branches) else f"--timeout must be a finite number between 0 and {int(MAX_TIMEOUT)} seconds")
    if skip_worker and worker_host is not None:
        raise ValueError("--skip-worker cannot be combined with --worker-host")
    cfg, cfg_err = _load_fleet_config(fleet_config=fleet_config, env=eff_env, home=home)
    env_set = "CODE_MOWER_FLEET_REPOS" in eff_env
    explicit_empty, repos = (("repos" in cfg) or (fleet_repos is not None) or env_set), (_parse_repo_list(fleet_repos) if fleet_repos is not None else (_parse_repo_list(str(eff_env.get("CODE_MOWER_FLEET_REPOS") or "").strip()) if env_set else _parse_repo_list(cfg.get("repos"))))
    if not repos and not explicit_empty and cfg_err is None and not prune_merged_branches and (detected := detect_repo_slug(cwd or Path.cwd())):
        repos = [detected]
    eff_gate = cloud_gate_url if cloud_gate_url is not None else (str(eff_env.get("CODE_MOWER_CLOUD_GATE_URL") or cfg.get("cloud_gate_url") or "").strip() or None)
    eff_runners, eff_worker_host, explicit_worker_host = _resolve_fleet_hosts(worker_host=worker_host, runners_host=runners_host, skip_worker=skip_worker, env=eff_env, cfg=cfg)
    raw_cfg_slug = cfg.get("gate_app_slug")
    eff_app_slug: Any = gate_app_slug if gate_app_slug is not None else (str(eff_env.get("CODE_MOWER_GATE_APP_SLUG") or "").strip() or (raw_cfg_slug if (raw_cfg_slug is not None and not isinstance(raw_cfg_slug, str)) else (str(raw_cfg_slug or "").strip() or DEFAULT_GATE_APP_SLUG)))
    target_ver, target_sha, target_check = _resolve_target_release(target_version=target_version, offline=offline, timeout=timeout, gh_api=upstream_gh, pypi_fetcher=pypi_fetcher)
    checks: list[DoctorCheck] = [*([cfg_err] if cfg_err else []), target_check]
    with ThreadPoolExecutor(max_workers=min(8, max(3, len(repos) + 3))) as pool:
        repo_futs = [] if offline else [pool.submit(_inspect_repo, repo, target_ver=target_ver, target_sha=target_sha, prune_merged_branches=(prune_merged_branches and cfg_err is None), timeout=timeout, gh_host=gh_host, gh_api=eff_gh, prune_branch=eff_prune_fn) for repo in repos]
        rules_fut, runners_fut, gate_fut = pool.submit(_check_agent_rules, rules_check_fn, env=eff_env, home=home, cwd=cwd), pool.submit(_probe_runners, eff_runners, target_ver=target_ver, timeout=timeout, offline=offline, runner_status_fn=runner_status_fn, env=eff_env, home=home), pool.submit(_probe_cloud_gate_health, eff_gate, timeout=timeout, offline=offline, http_probe=eff_http)
        repo_results = [f.result() for f in repo_futs]
        runners_chk, runners_payload = runners_fut.result()
        gate_checks, readyz_profile, gate_probed, readyz_worker_pool = gate_fut.result()
        if gate_probed:
            owner_types = {res["repo"].split("/", 1)[0].lower(): str(res.get("owner_type") or "") for res in repo_results if "/" in res["repo"] and res.get("owner_type")}
            gate_checks.append(_check_cloud_gate_app_permissions(eff_gh, app_slug=eff_app_slug, profile=readyz_profile, repos=repos, timeout=timeout, gh_host=gh_host, owner_types=owner_types))
        worker_checks = (
            [DoctorCheck("fleet.worker_online", STATUS_SKIP, "skipped (--skip-worker)"), DoctorCheck("fleet.worker_version", STATUS_SKIP, "skipped (--skip-worker)")]
            if skip_worker
            else _check_worker_fleet(worker_pool=readyz_worker_pool, worker_enabled=bool(cfg.get("worker_enabled") is True), runners_host=eff_worker_host, explicit_worker_host=explicit_worker_host, target_ver=target_ver, timeout=timeout, offline=offline, skip_smoke=skip_smoke, worker_status_fn=worker_status_fn, worker_smoke_fn=worker_smoke_fn, env=eff_env, home=home)
        )
        oauth_worker_host = eff_worker_host
        if oauth_worker_host is None and skip_worker:
            with suppress(ValueError, runners.RunnerError):
                oauth_worker_host = _configured_worker_host(env=eff_env, cfg=cfg)
        oauth_chk = _check_claude_oauth_expiry(runners_status=runners_payload, runners_host=eff_runners, worker_host=oauth_worker_host, offline=offline, env=eff_env, home=home)
        checks.extend(([DoctorCheck("fleet.repos", STATUS_SKIP, f"skipped {len(repos)} repo check(s) in --offline mode")] if (offline and repos) else ([DoctorCheck("fleet.repos", STATUS_WARN, "no fleet repos configured", remediation="Pass --fleet-repos owner/repo,owner/other-repo or configure fleet.json.")] if (not repos and cfg_err is None) else [])) + [c for res in repo_results for c in res["checks"]] + _evaluate_fleet_vars(repo_results) + [rules_fut.result(), runners_chk, oauth_chk, *gate_checks, *worker_checks])
    return FleetReport(target_ver, target_sha, tuple(repos), tuple(checks), int((time.monotonic() - started) * 1000))
def render_fleet_text(report: FleetReport) -> str:
    return "\n".join(["Code Mower doctor --fleet", f"Status: {report.status} (target: v{report.target_version}, repos: {len(report.repos)}, elapsed: {report.elapsed_ms / 1000:.2f}s)", f"Checks: {len(report.checks)} total, {report.passed} passed, {report.warnings} warnings, {report.failures} failed, {report.skipped} skipped", *(ln for c in report.checks for ln in (f"- {c.status.upper()} {c.name}: {c.message}", *([f"  remediation: {c.remediation}"] if c.remediation else [])))]) + "\n"
def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="code-mower doctor --fleet", description="Run a deterministic fleet consistency audit across repos, rules, worker, and Cloud Gate.")
    for flags, kw in ((("--fleet",), {"action": "store_true"}), (("--fleet-repos",), {"action": "append", "default": None}), (("--fleet-config",), {"type": Path, "default": None}), (("--prune-merged-branches", "--fix-orphans"), {"dest": "prune_merged_branches", "action": "store_true"}), (("--worker-host",), {"default": None, "help": "SSH host (or 'local') for the audit worker daemon."}), (("--skip-worker",), {"action": "store_true", "help": "Skip audit worker checks."}), (("--runners-host",), {"default": None, "help": "Deprecated: SSH host (or 'local') for legacy self-hosted Actions runners (fallback for --worker-host)."}), (("--cloud-gate-url",), {"default": None}), (("--gate-app-slug",), {"default": None}), (("--target-version",), {"default": None}), (("--offline",), {"action": "store_true"}), (("--skip-smoke",), {"action": "store_true"}), (("--strict",), {"action": "store_true"}), (("--json",), {"action": "store_true"}), (("--timeout", "--http-timeout"), {"dest": "timeout", "type": float, "default": DEFAULT_TIMEOUT})):
        p.add_argument(*flags, **kw)
    args = p.parse_args(argv)
    try:
        report = run_fleet_doctor(fleet_repos=args.fleet_repos, fleet_config=args.fleet_config, prune_merged_branches=bool(args.prune_merged_branches), runners_host=args.runners_host, worker_host=args.worker_host, skip_worker=bool(args.skip_worker), cloud_gate_url=args.cloud_gate_url, gate_app_slug=args.gate_app_slug, target_version=args.target_version, offline=bool(args.offline), skip_smoke=bool(args.skip_smoke), timeout=float(args.timeout))
    except (ValueError, runners.RunnerError) as exc:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "mode": "doctor-fleet", "status": STATUS_FAIL, "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
        return 1
    print(json.dumps(report.as_dict(), indent=2, sort_keys=True) if args.json else render_fleet_text(report), end="\n" if args.json else "")
    return 1 if (report.failures or (args.strict and report.warnings)) else 0


def init_fleet_config(*, repos: Sequence[str] | str | None = None, worker_host: str | None = None, runners_host: str | None = None, cloud_gate_url: str | None = None, gate_app_slug: str | None = None, fleet_config: Path | None = None, force: bool = False, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: Path | None = None) -> tuple[Path, dict[str, Any]]:
    path = _default_fleet_config_path(fleet_config=fleet_config, env=env, home=home)
    payload: dict[str, Any] = {"repos": _parse_repo_list(repos) if repos is not None else ([d] if (d := detect_repo_slug(cwd or Path.cwd())) else [])}
    wh = _normalize_fleet_host(worker_host, "worker_host") if worker_host is not None else None
    rh = _normalize_fleet_host(runners_host, "runners_host") if runners_host is not None else None
    if wh is not None and rh is not None and wh != rh:
        raise ValueError(f"conflicting worker_host ({wh}) and runners_host ({rh})")
    if wh is not None:
        payload["worker_host"] = wh
    elif rh is not None:
        payload["runners_host"] = rh
    if cloud_gate_url is not None and cloud_gate_url.strip(): payload["cloud_gate_url"] = _validate_cloud_gate_url(cloud_gate_url)  # noqa: E701
    if gate_app_slug is not None and gate_app_slug.strip(): payload["gate_app_slug"] = _validate_app_slug(gate_app_slug)  # noqa: E701
    for check_p, kind in ((path.parent, "parent"), (path, "target")):
        try: st = os.lstat(check_p)  # noqa: E701
        except FileNotFoundError: continue  # noqa: E701
        if stat.S_ISLNK(st.st_mode): raise ValueError(f"refusing to write fleet config: {kind} path is a symlink")  # noqa: E701
        if kind == "parent" and not stat.S_ISDIR(st.st_mode): raise ValueError("refusing to write fleet config: parent path is not a directory")  # noqa: E701
        if kind == "target" and not stat.S_ISREG(st.st_mode): raise ValueError("refusing to write fleet config: target path is not a regular file")  # noqa: E701
        if kind == "target" and not force: raise ValueError(f"fleet config already exists: {path.name} (pass --force to overwrite)")  # noqa: E701
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if stat.S_ISLNK(os.lstat(path.parent).st_mode): raise ValueError("refusing to write fleet config: parent path is a symlink")  # noqa: E701
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            fh.flush(); os.fsync(fh.fileno())  # noqa: E702
        if force:
            with suppress(FileNotFoundError):
                st = os.lstat(path)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode): raise ValueError("refusing to write fleet config: target path is a symlink or non-regular file")  # noqa: E701
            os.replace(tmp_path, path)
        else:
            try: os.link(tmp_path, path)  # noqa: E701
            except FileExistsError as exc: raise ValueError(f"fleet config already exists: {path.name} (pass --force to overwrite)") from exc  # noqa: E701
            os.unlink(tmp_path)
    except Exception:
        if fd >= 0: os.close(fd)  # noqa: E701
        with suppress(OSError): os.unlink(tmp_path)  # noqa: E701
        raise
    return path, payload
def _mapping_unique_value(node: yaml.Node | None, key: str) -> tuple[yaml.Node | None, bool]:
    if not isinstance(node, yaml.MappingNode): return None, False  # noqa: E701
    hits = [v for k, v in node.value if isinstance(k, yaml.ScalarNode) and k.value == key]
    return (hits[0], False) if len(hits) == 1 else ((None, True) if len(hits) > 1 else (None, False))
def _scalar_replace_span(text: str, node: yaml.Node, new_value: str, target_ref: str) -> tuple[int, int, str] | None:
    if not isinstance(node, yaml.ScalarNode) or node.start_mark.line != node.end_mark.line or node.style not in (None, "", "'", '"'): return None  # noqa: E701
    q, start, end, repl = (node.style if node.style in ("'", '"') else ""), node.start_mark.index, node.end_mark.index, f"{node.style if node.style in (chr(39), chr(34)) else ''}{new_value}{node.style if node.style in (chr(39), chr(34)) else ''}"
    if text[start:end] != f"{q}{node.value}{q}": return None  # noqa: E701
    line_end = text.find("\n", end)
    tail_end = (len(text) if line_end == -1 else line_end)
    if tail_end > end and text[tail_end - 1] == "\r": tail_end -= 1  # noqa: E701
    if (m := re.match(r"^([ \t]*#[ \t]*)(\S+)(.*)", text[end:tail_end])) and (cmt_ver := _norm_ver(m.group(2))) is not None:
        tgt_ver = _norm_ver(target_ref)
        if tgt_ver is not None and not _vers_equal(cmt_ver, tgt_ver):
            end, repl = tail_end, f"{repl}{m.group(1)}v{tgt_ver}{m.group(3)}"
        elif tgt_ver is None and node.value != new_value:
            end, repl = tail_end, (f"{repl}{m.group(1)}{m.group(3).lstrip()}" if m.group(3).strip() else repl)
    return start, end, repl
def _valid_immutable_target_ref(raw: str) -> bool:
    return bool(_IMMUTABLE_RUNTIME_REF_RE.fullmatch(raw))
def _plan_thin_workflow_upgrade(path: str, text: str, target_ref: str) -> dict[str, Any]:
    try:
        if any(isinstance(ev, yaml.AliasEvent) or getattr(ev, "anchor", None) for ev in yaml.parse(text, Loader=yaml.BaseLoader)):
            return {"path": path, "state": "unsupported", "reason": "YAML anchors/aliases are not supported"}
        root = yaml.compose(text, Loader=yaml.BaseLoader)
    except (yaml.YAMLError, ValueError, TypeError, RecursionError): return {"path": path, "state": "unsupported", "reason": "invalid YAML"}  # noqa: E701
    jobs, dup_jobs = _mapping_unique_value(root, "jobs")
    if dup_jobs: return {"path": path, "state": "unsupported", "reason": "duplicate jobs key"}  # noqa: E701
    if not isinstance(jobs, yaml.MappingNode): return {"path": path, "state": "non_thin"}  # noqa: E701
    matches: list[tuple[str, yaml.Node, yaml.Node | None, yaml.Node | None, yaml.Node | None]] = []
    for jk, jv in jobs.value:
        if not isinstance(jk, yaml.ScalarNode) or not isinstance(jv, yaml.MappingNode): continue  # noqa: E701
        uses_node, dup_uses = _mapping_unique_value(jv, "uses")
        if dup_uses: return {"path": path, "state": "unsupported", "reason": f"duplicate uses key in job {jk.value}"}  # noqa: E701
        if not isinstance(uses_node, yaml.ScalarNode) or not uses_node.value.lower().startswith("codemower-ai/code-mower/.github/workflows/"): continue  # noqa: E701
        with_node, dup_with = _mapping_unique_value(jv, "with")
        if dup_with: return {"path": path, "state": "unsupported", "reason": f"duplicate with key in job {jk.value}"}  # noqa: E701
        rr_node, dup_rr = _mapping_unique_value(with_node, "runtime_ref")
        if dup_rr: return {"path": path, "state": "unsupported", "reason": f"duplicate runtime_ref in job {jk.value}"}  # noqa: E701
        sec_node, dup_sec = _mapping_unique_value(jv, "secrets")
        if dup_sec: return {"path": path, "state": "unsupported", "reason": f"duplicate secrets key in job {jk.value}"}  # noqa: E701
        matches.append((jk.value, uses_node, with_node, rr_node, sec_node))
    if not matches: return {"path": path, "state": "non_thin"}  # noqa: E701
    if len(matches) > 1: return {"path": path, "state": "unsupported", "reason": "multiple thin-caller jobs in workflow"}  # noqa: E701
    job_name, uses_node, with_node, rr_node, sec_node = matches[0]
    if "@" not in uses_node.value: return {"path": path, "state": "unsupported", "reason": "thin-caller uses missing @ref"}  # noqa: E701
    u_path, cur_ref = uses_node.value.rsplit("@", 1)
    if not _THIN_USES_PATH_RE.fullmatch(u_path) or u_path.lower() not in _REQ_RUNTIME_REUSABLES or not cur_ref or not _safe_ref(cur_ref) or any(c in cur_ref for c in ("#", "@", "'", '"')):
        return {"path": path, "state": "unsupported", "reason": "unexpected thin-caller uses format"}
    if rr_node is None: return {"path": path, "state": "unsupported", "reason": "missing required runtime_ref"}  # noqa: E701
    if (_SHA40_RE.fullmatch(cur_ref) or (isinstance(rr_node, yaml.ScalarNode) and _SHA40_RE.fullmatch(rr_node.value))) and not _SHA40_RE.fullmatch(target_ref):
        return {"path": path, "state": "unsupported", "reason": "sha_pin_requires_sha_target"}
    uses_span = _scalar_replace_span(text, uses_node, f"{u_path}@{target_ref}", target_ref)
    if uses_span is None: return {"path": path, "state": "unsupported", "reason": "non-rewriteable thin-caller uses scalar"}  # noqa: E701
    if not isinstance(rr_node, yaml.ScalarNode) or "${{" in rr_node.value or (rr_span := _scalar_replace_span(text, rr_node, target_ref, target_ref)) is None: return {"path": path, "state": "unsupported", "reason": "dynamic or non-rewriteable runtime_ref"}  # noqa: E701
    updated, wf_rel = text, u_path.split("/", 2)[2]
    for start, end, repl in sorted([uses_span, rr_span], key=lambda item: item[0], reverse=True): updated = updated[:start] + repl + updated[end:]  # noqa: E701
    if sec_node is not None and not isinstance(sec_node, yaml.MappingNode) and not (isinstance(sec_node, yaml.ScalarNode) and sec_node.value.strip().lower() == "inherit"):
        return {"path": path, "state": "unsupported", "reason": "unexpected secrets value in thin-caller job"}
    def _typed_scalar(n: yaml.Node) -> Any:
        if not isinstance(n, yaml.ScalarNode): return None  # noqa: E701
        if n.style in ("'", '"', "|", ">"): return n.value  # noqa: E701
        try: val = yaml.safe_load(n.value)  # noqa: E701
        except (yaml.YAMLError, ValueError, TypeError, RecursionError): return None  # noqa: E701
        return val if isinstance(val, (bool, int, float, str)) else None
    secrets_inherit = isinstance(sec_node, yaml.ScalarNode) and sec_node.value.strip().lower() == "inherit"
    req_secrets = {k.value: (v.value.strip() if isinstance(v, yaml.ScalarNode) else "") for k, v in sec_node.value if isinstance(k, yaml.ScalarNode)} if isinstance(sec_node, yaml.MappingNode) else {}
    cfg_in_node, dup_cfg_in = _mapping_unique_value(with_node, "config_path")
    if dup_cfg_in: return {"path": path, "state": "unsupported", "reason": f"duplicate config_path in job {job_name}"}  # noqa: E701
    cfg_path_val = (cfg_in_node.value.strip() if isinstance(cfg_in_node, yaml.ScalarNode) else ("<non-scalar>" if cfg_in_node is not None else None))
    if updated == text: return {"path": path, "state": "up_to_date", "current_ref": cur_ref, "target_ref": target_ref, "reusable_path": wf_rel, "config_path": cfg_path_val}  # noqa: E701
    try:
        vjob, _ = _mapping_unique_value(_mapping_unique_value(yaml.compose(updated, Loader=yaml.BaseLoader), "jobs")[0], job_name)
        vuses, vwith = _mapping_unique_value(vjob, "uses")[0], _mapping_unique_value(vjob, "with")[0]
        vrr = _mapping_unique_value(vwith, "runtime_ref")[0]
        ok = isinstance(vuses, yaml.ScalarNode) and vuses.value == f"{u_path}@{target_ref}" and isinstance(vrr, yaml.ScalarNode) and vrr.value == target_ref
        req_inputs = {k.value: _typed_scalar(v) for k, v in vwith.value if isinstance(k, yaml.ScalarNode)} if (ok and isinstance(vwith, yaml.MappingNode)) else {}
    except (yaml.YAMLError, ValueError, TypeError, RecursionError): ok, req_inputs = False, {}  # noqa: E701
    return {"path": path, "state": "needs_upgrade", "current_ref": cur_ref, "target_ref": target_ref, "reusable_path": wf_rel, "config_path": cfg_path_val, "req_inputs": req_inputs, "req_secrets": req_secrets, "secrets_inherit": secrets_inherit, "updated_text": updated} if ok else {"path": path, "state": "unsupported", "reason": "post-rewrite YAML verification failed"}
def _rewrite_pin_version_comment(comment: str, cur_ref: str, target_ref: str) -> str:
    if (m := re.match(r"^([ \t]*#[ \t]*)(\S+)(.*)", comment)) and (cmt_ver := _norm_ver(m.group(2))) is not None:
        tgt_ver = _norm_ver(target_ref)
        if tgt_ver is not None and not _vers_equal(cmt_ver, tgt_ver):
            return f"{m.group(1)}v{tgt_ver}{m.group(3)}"
        if tgt_ver is None and cur_ref != target_ref:
            return f"{m.group(1)}{m.group(3).lstrip()}" if m.group(3).strip() else ""
    return comment
def _plan_standalone_pin_upgrade(text: str, target_ref: str) -> dict[str, Any]:
    norm = text.replace("\r\n", "\n")
    try:
        upgrade._validate_standalone_pin_shell_lines(norm, STANDALONE_PIN_PATH)
    except upgrade.UpgradeError as exc:
        return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": str(exc)}
    allowed_keys = frozenset({upgrade.STANDALONE_REF_KEY, upgrade.STANDALONE_REPO_URL_KEY})
    ref_hits: list[tuple[str, str]] = []
    url_hits = 0
    for ln in norm.split("\n"):
        code_ln = upgrade._split_pin_comment(ln)[0].strip()
        if not code_ln:
            continue
        if "=" not in code_ln:
            if not set(code_ln.split()[1:]) <= allowed_keys:
                return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": "unsupported export key in standalone pin"}
            continue
        raw_k, _, raw_v = ln.partition("=")
        key = upgrade._parse_pin_assignment_key(raw_k)
        if key not in allowed_keys:
            return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": f"unsupported override key in standalone pin: {key}"}
        if key == upgrade.STANDALONE_REPO_URL_KEY:
            url_hits += 1
            if url_hits > 1:
                return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": f"duplicate {upgrade.STANDALONE_REPO_URL_KEY}"}
            try: url_val = upgrade._parse_env_value(raw_v, key)  # noqa: E701
            except upgrade.UpgradeError as exc: return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": str(exc)}  # noqa: E701
            if not url_val or url_val.rstrip("/").lower() not in _UPSTREAM_URLS:
                return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": "unexpected standalone repo URL"}
        else:
            try:
                cur_ref = upgrade._parse_env_value(raw_v, key)
                upgrade._validate_pin_ref(cur_ref)
            except (upgrade.UpgradeError, ValueError) as exc:
                return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": f"invalid {upgrade.STANDALONE_REF_KEY} value: {exc}"}
            _, comment = upgrade._split_pin_comment(raw_v, at_word_start=False)
            ref_hits.append((cur_ref, comment))
    if not ref_hits:
        return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": f"missing {upgrade.STANDALONE_REF_KEY}"}
    if len(ref_hits) > 1:
        return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": f"duplicate {upgrade.STANDALONE_REF_KEY}"}
    cur_ref, old_comment = ref_hits[0]
    if _SHA40_RE.fullmatch(cur_ref) and not _SHA40_RE.fullmatch(target_ref):
        return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": "sha_pin_requires_sha_target"}
    new_comment = _rewrite_pin_version_comment(old_comment, cur_ref, target_ref)
    if cur_ref == target_ref and new_comment == old_comment:
        return {"path": STANDALONE_PIN_PATH, "state": "up_to_date", "current_ref": cur_ref, "target_ref": target_ref}
    try:
        pre_norm = norm
        if new_comment != old_comment:
            rebuilt = []
            for ln in norm.splitlines(keepends=True):
                body, eol = (ln[:-1], "\n") if ln.endswith("\n") else (ln, "")
                code_ln = upgrade._split_pin_comment(body)[0].strip()
                if code_ln and "=" in code_ln and upgrade._parse_pin_assignment_key(body.partition("=")[0]) == upgrade.STANDALONE_REF_KEY:
                    lhs, _, rhs = body.partition("=")
                    rhs_val, _ = upgrade._split_pin_comment(rhs, at_word_start=False)
                    body = f"{lhs}={rhs_val.rstrip()}{f' {new_comment.lstrip()}' if new_comment else ''}"
                rebuilt.append(body + eol)
            pre_norm = "".join(rebuilt)
        updated = upgrade._update_standalone_pin_ref_in_place(pre_norm, target_ref)
        upgrade._validate_standalone_pin_shell_lines(updated, STANDALONE_PIN_PATH)
    except upgrade.UpgradeError as exc:
        return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": str(exc)}
    return {"path": STANDALONE_PIN_PATH, "state": "needs_upgrade", "current_ref": cur_ref, "target_ref": target_ref, "updated_text": updated}
def _verify_regular_git_path(gh_api: GhApiFn, repo: str, base_tree: str, rel_path: str, *, tree_cache: dict[str, Mapping[str, Mapping[str, Any]]], timeout: float) -> tuple[str | None, str | None]:
    cur_tree, parts = base_tree, [p for p in rel_path.split("/") if p]
    for idx, seg in enumerate(parts):
        if cur_tree not in tree_cache:
            t_obj, _, t_err = gh_api(f"repos/{repo}/git/trees/{cur_tree}", timeout=timeout)
            if t_err is not None or not isinstance(t_obj, Mapping) or not isinstance(t_obj.get("tree"), list) or bool(t_obj.get("truncated")):
                return None, f"cannot verify git tree for {rel_path}: {t_err or 'invalid or truncated tree'}"
            tree_cache[cur_tree] = {str(e["path"]): e for e in t_obj["tree"] if isinstance(e, Mapping) and isinstance(e.get("path"), str)}
        entry = tree_cache[cur_tree].get(seg)
        if not isinstance(entry, Mapping): return None, f"git tree entry missing for {rel_path}"  # noqa: E701
        mode, etype = str(entry.get("mode") or ""), str(entry.get("type") or "")
        if idx < len(parts) - 1:
            if mode != "040000" or etype != "tree" or not _SHA40_RE.fullmatch(nxt := str(entry.get("sha") or "")):
                return None, f"non-directory parent {seg!r} (mode={mode or 'unknown'})"
            cur_tree = nxt
        else:
            if mode not in {"100644", "100755"} or etype != "blob":
                return None, f"non-regular file mode {mode or 'unknown'} (type={etype or 'unknown'})"
            return mode, None
    return None, "empty path"
def _workflow_pin_conflict(gh_api: GhApiFn, repo: str, base_sha: str, skip_wfs: set[str], target_ref: str, *, timeout: float) -> str | None:
    wf_entries, wf_st, wf_err = gh_api(f"repos/{repo}/contents/.github/workflows?ref={url_parse.quote(base_sha, safe='')}", timeout=timeout)
    if wf_err is not None or not isinstance(wf_entries, list):
        return None if wf_st == 404 else f"cannot inspect .github/workflows: {wf_err or 'invalid response'}"
    if any(isinstance(e, Mapping) and e.get("type") != "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml")) for e in wf_entries):
        return "non-regular workflow entry in .github/workflows"
    wfs = [str(e["path"]) for e in wf_entries if isinstance(e, Mapping) and e.get("type") == "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml"))]
    if len(wfs) > MAX_WORKFLOW_FILES: return f"workflow count ({len(wfs)}) exceeds scan limit"  # noqa: E701
    for wf_p in wfs:
        wf_t, _, _, err = _fetch_file_with_sha(gh_api, repo, wf_p, timeout=timeout, ref=base_sha, strict_utf8=True)
        if err is not None or wf_t is None: return f"unreadable {wf_p}: {err or 'empty'}"  # noqa: E701
        try: doc = yaml.load(wf_t, Loader=yaml.BaseLoader)  # noqa: E701
        except (yaml.YAMLError, ValueError, TypeError, RecursionError): return f"invalid YAML in {wf_p}"  # noqa: E701
        if not isinstance(doc, Mapping): continue  # noqa: E701
        jobs = doc.get("jobs") if isinstance(doc.get("jobs"), Mapping) else {}
        if wf_p not in skip_wfs:
            for j in jobs.values():
                if isinstance(j, Mapping) and isinstance(u := j.get("uses"), str) and u.lower().startswith("codemower-ai/code-mower/.github/workflows/"):
                    cur_u = u.rsplit("@", 1)[1].strip() if "@" in u else ""
                    rr = str(j["with"]["runtime_ref"]).strip() if (isinstance(j.get("with"), Mapping) and j["with"].get("runtime_ref") is not None) else ""
                    if cur_u != target_ref or (rr and rr != target_ref): return f"conflicting workflow pin in {wf_p}"  # noqa: E701
        steps = [s for j in jobs.values() if isinstance(j, Mapping) and isinstance(j.get("steps"), list) for s in j["steps"] if isinstance(s, Mapping)]
        env_maps = [e for e in (doc.get("env"), *(j.get("env") for j in jobs.values() if isinstance(j, Mapping)), *(s.get("env") for s in steps)) if isinstance(e, Mapping)]
        for em in env_maps:
            if any(isinstance(em.get(k), str) and em[k].strip() for k in (*_STANDALONE_OVR_KEYS, "CODE_MOWER_STANDALONE_PIN_FILE", "CODE_MOWER_STANDALONE_VENV")): return f"standalone override in {wf_p}"  # noqa: E701
            if isinstance(su := em.get("CODE_MOWER_STANDALONE_REPO_URL"), str) and (su_c := su.strip()) and ("${{" in su_c or su_c.rstrip("/").lower() not in _UPSTREAM_URLS): return f"unexpected standalone repo URL in {wf_p}"  # noqa: E701
            if isinstance(sr := em.get("CODE_MOWER_STANDALONE_REF"), str) and (sr_c := sr.strip()) and sr_c != target_ref: return f"conflicting CODE_MOWER_STANDALONE_REF in {wf_p}"  # noqa: E701
        for st in steps:
            if isinstance(su := st.get("uses"), str) and su.lower().startswith("codemower-ai/code-mower") and (su.rsplit("@", 1)[1].strip() if "@" in su else "") != target_ref: return f"conflicting workflow pin in {wf_p}"  # noqa: E701
            if isinstance(run_s := st.get("run"), str) and ("CODE_MOWER_STANDALONE_" in run_s or "codemower-ai/code-mower@" in run_s.lower() or upgrade.WORKFLOW_LITERAL_PIN_RE.search(run_s)): return f"workflow shell pin/override in {wf_p}"  # noqa: E701
    return None
def _repo_has_embedded_identity_files(gh_api: GhApiFn, repo: str, base_sha: str, *, timeout: float) -> bool:
    wf_entries, wf_st, wf_err = gh_api(f"repos/{repo}/contents/.github/workflows?ref={url_parse.quote(base_sha, safe='')}", timeout=timeout)
    if wf_err is not None or not isinstance(wf_entries, list):
        return wf_st != 404
    if any(isinstance(e, Mapping) and e.get("type") != "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml")) for e in wf_entries):
        return True
    all_wfs = [str(e["path"]) for e in wf_entries if isinstance(e, Mapping) and e.get("type") == "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml"))]
    if len(all_wfs) > MAX_WORKFLOW_FILES:
        return True
    for wf_p in all_wfs:
        wf_t, _, _, err = _fetch_file_with_sha(gh_api, repo, wf_p, timeout=timeout, ref=base_sha)
        if err is not None or wf_t is None or any(tok in wf_t for tok in ("CODE_MOWER_AUTHOR_EXCLUSION_JSON", "CODE_MOWER_AGENT_PR_RULES_JSON")):
            return True
    _, _, mac_st, mac_err = _fetch_file_with_sha(gh_api, repo, "tools/lanes/run_mac_lane.sh", timeout=timeout, ref=base_sha)
    return mac_err is None or mac_st != 404
def _valid_required_secret_val(raw: str | None) -> bool:
    return isinstance(raw, str) and bool(_DIRECT_SECRET_EXPR_RE.fullmatch(raw.strip()))
def _input_value_compatible(val: Any, expected_type: str) -> bool:
    if val is None or not isinstance(val, (bool, int, float, str)): return False  # noqa: E701
    if expected_type in {"", "string"}: return True  # noqa: E701
    if expected_type == "boolean": return isinstance(val, bool)  # noqa: E701
    if expected_type == "number": return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)  # noqa: E701
    return False
def _verify_upstream_reusables(upstream_gh: GhApiFn, target_ref: str, caller_contracts: Sequence[tuple[str, str, str, Mapping[str, Any], Mapping[str, str], bool]], *, timeout: float) -> None:
    c_obj, _, c_err = upstream_gh(f"repos/{UPSTREAM_REPO}/commits/{target_ref}" if _SHA40_RE.fullmatch(target_ref) else f"repos/{UPSTREAM_REPO}/commits/refs/tags/{url_parse.quote(target_ref, safe='')}", timeout=timeout)
    c_sha = str(c_obj.get("sha") or "") if (c_err is None and isinstance(c_obj, Mapping)) else ""
    if c_err is not None or not _SHA40_RE.fullmatch(c_sha) or (_SHA40_RE.fullmatch(target_ref) and c_sha.lower() != target_ref.lower()): raise ValueError(f"cannot verify target ref {target_ref!r} on {UPSTREAM_REPO}: {c_err or 'invalid commit response'}")  # noqa: E701
    schemas: dict[str, tuple[dict[str, str], set[str], set[str], set[str]]] = {}
    for wf_rel in sorted({c[2] for c in caller_contracts}):
        wf_text, _, _, f_err = _fetch_file_with_sha(upstream_gh, UPSTREAM_REPO, wf_rel, timeout=timeout, ref=target_ref)
        if f_err is not None or wf_text is None: raise ValueError(f"upstream reusable workflow {wf_rel}@{target_ref} not verified on {UPSTREAM_REPO}: {f_err or 'empty'}")  # noqa: E701
        try: doc = yaml.load(wf_text, Loader=yaml.BaseLoader)  # noqa: E701
        except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc: raise ValueError(f"upstream reusable workflow {wf_rel}@{target_ref} invalid YAML: {exc.__class__.__name__}") from exc  # noqa: E701
        wc = doc.get("on", {}).get("workflow_call") if (isinstance(doc, Mapping) and isinstance(doc.get("on"), Mapping)) else None
        if not isinstance(wc, Mapping): raise ValueError(f"upstream workflow {wf_rel}@{target_ref} missing on.workflow_call")  # noqa: E701
        in_map = wc["inputs"] if isinstance(wc.get("inputs"), Mapping) else {}
        sec_map = wc["secrets"] if isinstance(wc.get("secrets"), Mapping) else {}
        in_types = {k: (str(v.get("type") or "").strip().lower() if isinstance(v, Mapping) else "") for k, v in in_map.items()}
        req_in = {k for k, v in in_map.items() if isinstance(v, Mapping) and str(v.get("required") or "").strip().lower() == "true" and "default" not in v}
        req_sec = {k for k, v in sec_map.items() if isinstance(v, Mapping) and str(v.get("required") or "").strip().lower() == "true"}
        schemas[wf_rel] = (in_types, req_in, set(sec_map), req_sec)
    for repo, wf_path, wf_rel, passed_in_map, passed_sec_map, inherit_sec in caller_contracts:
        in_types, req_in, avail_sec, req_sec = schemas[wf_rel]
        passed_in = set(passed_in_map)
        bad_types = sorted(k for k, v in passed_in_map.items() if k in in_types and not _input_value_compatible(v, in_types[k]))
        sec_issues = [f"unverifiable_required_secret:{k}" for k in sorted(req_sec)] if inherit_sec else [*(f"secret:{k}" for k in sorted(set(passed_sec_map) - avail_sec)), *(f"missing_secret:{k}" for k in sorted(k for k in req_sec if not _valid_required_secret_val(passed_sec_map.get(k))))]
        issues = [*(f"input:{k}" for k in sorted(passed_in - set(in_types))), *(f"missing_input:{k}" for k in sorted(req_in - passed_in)), *(f"input_type:{k}" for k in bad_types), *sec_issues]
        if issues:
            raise ValueError(f"upstream {wf_rel}@{target_ref} incompatible with {repo}:{wf_path} ({', '.join(issues)})")
def _apply_repo_thin_upgrade(repo: str, default_branch: str, base_sha: str, target_ref: str, builder: str, updates: Sequence[tuple[str, ...]], *, timeout: float, gh_api: GhApiFn) -> dict[str, Any]:
    if not _safe_ref(default_branch) or not _SHA40_RE.fullmatch(base_sha) or not updates: raise ValueError("missing default branch, base SHA, or file updates for apply")  # noqa: E701
    branch = f"{builder}/fleet-upgrade-{(re.sub(r'[^A-Za-z0-9._-]+', '-', target_ref).strip('.-')[:40] or 'pin').removesuffix('.lock') or 'pin'}"
    if not _safe_ref(branch) or branch == default_branch or branch.endswith(".lock"): raise ValueError("refusing unsafe or default-branch upgrade target")  # noqa: E701
    bc, _, bc_err = gh_api(f"repos/{repo}/git/commits/{base_sha}", timeout=timeout)
    base_tree = str((bc.get("tree") or {}).get("sha") or "") if (bc_err is None and isinstance(bc, Mapping) and isinstance(bc.get("tree"), Mapping)) else ""
    if bc_err is not None or not _SHA40_RE.fullmatch(base_tree): raise ValueError(f"cannot resolve base tree for {base_sha[:8]}: {bc_err or 'invalid commit payload'}")  # noqa: E701
    tr, _, tr_err = gh_api(f"repos/{repo}/git/trees", method="POST", timeout=timeout, body={"base_tree": base_tree, "tree": [{"path": u[0], "mode": (u[2] if len(u) > 2 else "100644"), "type": "blob", "content": u[1]} for u in updates]})
    new_tree = str(tr.get("sha") or "") if (tr_err is None and isinstance(tr, Mapping)) else ""
    if tr_err is not None or not _SHA40_RE.fullmatch(new_tree): raise ValueError(f"cannot create upgrade tree: {tr_err or 'invalid tree response'}")  # noqa: E701
    cm, _, cm_err = gh_api(f"repos/{repo}/git/commits", method="POST", timeout=timeout, body={"message": f"chore(code-mower): upgrade Code Mower pins to {target_ref}\n\nCODE_MOWER_BUILDER:{builder}", "tree": new_tree, "parents": [base_sha]})
    new_sha = str(cm.get("sha") or "") if (cm_err is None and isinstance(cm, Mapping)) else ""
    if cm_err is not None or not _SHA40_RE.fullmatch(new_sha): raise ValueError(f"cannot create upgrade commit: {cm_err or 'invalid commit response'}")  # noqa: E701
    if (br_err := gh_api(f"repos/{repo}/git/refs", method="POST", timeout=timeout, body={"ref": f"refs/heads/{branch}", "sha": new_sha})[2]) is not None: raise ValueError(f"cannot create branch {branch}: {br_err}")  # noqa: E701
    pr_payload, _, pr_err = gh_api(f"repos/{repo}/pulls", method="POST", timeout=timeout, body={"title": f"chore(code-mower): upgrade Code Mower pins to {target_ref}", "head": branch, "base": default_branch, "body": f"Updates Code Mower pins/config to `{target_ref}`:\n" + "\n".join(f"- `{u[0]}`" for u in updates)})
    if pr_err is not None or not isinstance(pr_payload, Mapping): raise ValueError(f"branch {branch} pushed ({new_sha[:8]}) but failed to open PR: {pr_err or 'invalid PR response'}")  # noqa: E701
    pr_num, pr_url = pr_payload.get("number"), str(pr_payload.get("html_url") or "")
    if not isinstance(pr_num, int): raise ValueError(f"upgrade PR created ({pr_url or branch}) without integer PR number")  # noqa: E701
    if (lbl_err := gh_api(f"repos/{repo}/issues/{pr_num}/labels", method="POST", timeout=timeout, body={"labels": [f"builder:{builder}"]})[2]) is not None: raise ValueError(f"PR #{pr_num} opened ({pr_url}) but failed to apply builder:{builder} label: {lbl_err}")  # noqa: E701
    return {"applied": True, "branch": branch, "pr_number": pr_num, "pr_url": pr_url}
def run_fleet_upgrade(*, target_ref: str | None = None, fleet_repos: Sequence[str] | str | None = None, fleet_config: Path | None = None, apply: bool = False, builder: str | None = None, timeout: float = DEFAULT_TIMEOUT, gh_api: GhApiFn | None = None, apply_fn: Callable[..., dict[str, Any]] | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: Path | None = None) -> dict[str, Any]:
    if not math.isfinite(timeout) or timeout <= 0 or timeout > MAX_TIMEOUT: raise ValueError(f"--timeout must be a finite number between 0 and {int(MAX_TIMEOUT)} seconds")  # noqa: E701
    resolved_ref, clean_builder = (f"v{__version__}" if target_ref is None else target_ref.strip()), (agent_setup.canonicalize_builder(builder) if builder is not None else None)
    if not _valid_immutable_target_ref(resolved_ref): raise ValueError(f"invalid --target-ref {target_ref!r}: must be a vX.Y.Z release tag or lowercase 40-hex commit SHA")  # noqa: E701
    if apply and clean_builder is None: raise ValueError("--apply requires explicit --builder <vendor> for commit trailer provenance")  # noqa: E701
    eff_env = os.environ if env is None else env
    gh_host = runners.validate_host(str(eff_env.get("GH_HOST") or "github.com").strip() or "github.com")
    eff_gh = (lambda ep, *, method="GET", timeout=DEFAULT_TIMEOUT, body=None: _default_gh_api(ep, method=method, timeout=timeout, hostname=gh_host, env=eff_env, body=body)) if gh_api is None else gh_api
    upstream_gh = (lambda ep, *, method="GET", timeout=DEFAULT_TIMEOUT, body=None: _default_gh_api(ep, method=method, timeout=timeout, hostname="github.com", env={**eff_env, "GH_HOST": "github.com"}, body=body)) if gh_api is None else gh_api
    eff_apply, (cfg, cfg_err) = (_apply_repo_thin_upgrade if apply_fn is None else apply_fn), _load_fleet_config(fleet_config=fleet_config, env=eff_env, home=home)
    if cfg_err is not None: raise ValueError(cfg_err.message)  # noqa: E701
    env_set = "CODE_MOWER_FLEET_REPOS" in eff_env
    repos = _parse_repo_list(fleet_repos) if fleet_repos is not None else (_parse_repo_list(str(eff_env.get("CODE_MOWER_FLEET_REPOS") or "").strip()) if env_set else _parse_repo_list(cfg.get("repos")))
    if not repos and not (("repos" in cfg) or (fleet_repos is not None) or env_set) and not apply and (detected := detect_repo_slug(cwd or Path.cwd())): repos = [detected]  # noqa: E701
    planned, caller_contracts, need_upstream_commit = [], [], False
    for repo in repos:
        meta, _, meta_err = eff_gh(f"repos/{repo}", timeout=timeout)
        if meta_err is not None or not isinstance(meta, Mapping): planned.append(({"repo": repo, "status": "error", "files": [], "applied": False, "error": f"cannot inspect {repo}: {meta_err or 'invalid response'}"}, "", [])); continue  # noqa: E701, E702
        default_branch = str(meta.get("default_branch") or "main")
        ref_obj, _, ref_err = eff_gh(f"repos/{repo}/git/ref/heads/{url_parse.quote(default_branch, safe='/')}", timeout=timeout)
        base_sha = str((ref_obj.get("object") or {}).get("sha") or "") if (ref_err is None and isinstance(ref_obj, Mapping) and isinstance(ref_obj.get("object"), Mapping)) else ""
        if ref_err is not None or not _SHA40_RE.fullmatch(base_sha): planned.append(({"repo": repo, "status": "error", "files": [], "applied": False, "error": f"cannot resolve {default_branch} head SHA: {ref_err or 'invalid ref'}"}, "", [])); continue  # noqa: E701, E702
        bc_obj, _, bc_err = eff_gh(f"repos/{repo}/git/commits/{base_sha}", timeout=timeout)
        base_tree = str((bc_obj.get("tree") or {}).get("sha") or "") if (bc_err is None and isinstance(bc_obj, Mapping) and isinstance(bc_obj.get("tree"), Mapping)) else ""
        if bc_err is not None or not _SHA40_RE.fullmatch(base_tree): planned.append(({"repo": repo, "status": "error", "files": [], "applied": False, "error": f"cannot resolve base tree for {base_sha[:8]}: {bc_err or 'invalid commit payload'}"}, base_sha, [])); continue  # noqa: E701, E702
        file_rows, updates, repo_contracts, repo_err, repo_pin_upgrade, thin_cfg_paths, tree_cache = [], [], [], None, False, [], {}
        for wf_path in FLEET_UPGRADE_WORKFLOWS:
            text, _, st_code, err = _fetch_file_with_sha(eff_gh, repo, wf_path, timeout=timeout, ref=base_sha, strict_utf8=True)
            if err is not None:
                if st_code == 404: continue  # noqa: E701
                repo_err = f"{wf_path}: {err}"; break  # noqa: E702
            wf_mode, tree_err = _verify_regular_git_path(eff_gh, repo, base_tree, wf_path, tree_cache=tree_cache, timeout=timeout)
            if tree_err is not None or wf_mode is None: repo_err = f"{wf_path}: {tree_err}"; break  # noqa: E701, E702
            plan = _plan_thin_workflow_upgrade(wf_path, text or "", resolved_ref)
            if plan["state"] == "unsupported": repo_err = f"{wf_path}: {plan.get('reason', 'unsupported thin-caller pattern')}"; break  # noqa: E701, E702
            if plan["state"] == "non_thin": file_rows.append({"path": wf_path, "state": "non_thin"}); continue  # noqa: E701, E702
            if plan.get("config_path") is not None: thin_cfg_paths.append(plan["config_path"])  # noqa: E701
            file_rows.append({"path": wf_path, "state": plan["state"], "current_ref": plan["current_ref"], "target_ref": plan["target_ref"]})
            if plan["state"] == "needs_upgrade":
                repo_contracts.append((repo, wf_path, plan["reusable_path"], plan["req_inputs"], plan["req_secrets"], plan["secrets_inherit"]))
                updates.append((wf_path, plan["updated_text"], wf_mode))
        thin_wf_paths = {f["path"] for f in file_rows if f["state"] in {"up_to_date", "needs_upgrade"}}
        has_non_thin_wf = any(f["state"] == "non_thin" for f in file_rows)
        if repo_err is None:
            pin_text, _, pin_st, pin_err = _fetch_file_with_sha(eff_gh, repo, STANDALONE_PIN_PATH, timeout=timeout, ref=base_sha, strict_utf8=True)
            if pin_err is not None:
                if pin_st != 404: repo_err = f"{STANDALONE_PIN_PATH}: {pin_err}"  # noqa: E701
            else:
                pin_mode, pin_tree_err = _verify_regular_git_path(eff_gh, repo, base_tree, STANDALONE_PIN_PATH, tree_cache=tree_cache, timeout=timeout)
                if pin_tree_err is not None or pin_mode is None: repo_err = f"{STANDALONE_PIN_PATH}: {pin_tree_err}"  # noqa: E701
                else:
                    pin_plan = _plan_standalone_pin_upgrade(pin_text or "", resolved_ref)
                    if pin_plan["state"] == "unsupported": repo_err = f"{STANDALONE_PIN_PATH}: {pin_plan.get('reason', 'unsupported standalone pin')}"  # noqa: E701
                    else:
                        file_rows.append({"path": STANDALONE_PIN_PATH, "state": pin_plan["state"], "current_ref": pin_plan["current_ref"], "target_ref": pin_plan["target_ref"]})
                        if pin_plan["state"] == "needs_upgrade":
                            if conflict := _workflow_pin_conflict(eff_gh, repo, base_sha, {u[0] for u in updates}, resolved_ref, timeout=timeout):
                                repo_err = f"{STANDALONE_PIN_PATH}: {conflict}"
                            else:
                                updates.append((STANDALONE_PIN_PATH, pin_plan["updated_text"], pin_mode))
                                repo_pin_upgrade = True
        uses_default_cfg = all(p in {"code-mower.yml", "./code-mower.yml"} for p in thin_cfg_paths)
        zero_workflow_mode = False
        if repo_err is None and thin_wf_paths and not has_non_thin_wf and uses_default_cfg:
            _, _, pol_st, pol_err = _fetch_file_with_sha(eff_gh, repo, policy_spec.POLICY_SPEC_PATH, timeout=timeout, ref=base_sha)
            if pol_err is not None and pol_st == 404:
                cfg_text, _, cfg_st, cfg_err = _fetch_file_with_sha(eff_gh, repo, "code-mower.yml", timeout=timeout, ref=base_sha, strict_utf8=True)
                if cfg_err is not None:
                    if cfg_st != 404: repo_err = f"code-mower.yml: {cfg_err}"  # noqa: E701
                else:
                    cfg_mode, cfg_tree_err = _verify_regular_git_path(eff_gh, repo, base_tree, "code-mower.yml", tree_cache=tree_cache, timeout=timeout)
                    if cfg_tree_err is not None or cfg_mode is None: repo_err = f"code-mower.yml: {cfg_tree_err}"  # noqa: E701
                    else:
                        synced_cfg, cfg_changed = upgrade.sync_antigravity_builder_identity(cfg_text or "")
                        if cfg_changed and not _repo_has_embedded_identity_files(eff_gh, repo, base_sha, timeout=timeout):
                            cfg_valid = False
                            with suppress(cm_config.ConfigError, ValueError, TypeError):
                                cfg_valid = not cm_config.validate_config(cm_config.load_config_text(cfg_text or "")) and not cm_config.validate_config(cm_config.load_config_text(synced_cfg))
                            if cfg_valid:
                                file_rows.append({"path": "code-mower.yml", "state": "needs_upgrade", "reason": "sync_builder_antigravity"})
                                updates.append(("code-mower.yml", synced_cfg, cfg_mode))
        elif repo_err is None and not file_rows:
            pol_spec, pol_err, pol_invalid, _ = _fetch_policy_spec(eff_gh, repo, timeout=timeout, ref=base_sha, base_tree=base_tree, tree_cache=tree_cache)
            if pol_err is not None:
                repo_err = f"{policy_spec.POLICY_SPEC_PATH}: {'invalid policy spec: ' if pol_invalid else ''}{pol_err}"
            elif pol_spec is not None:
                if conflict_err := _check_legacy_config_conflict(eff_gh, repo, timeout=timeout, ref=base_sha):
                    repo_err = f"{policy_spec.POLICY_SPEC_PATH}: {conflict_err}"
                elif pol_spec.gate_publisher == "cloud_app":
                    has_legacy_wf, wf_scan_err = _has_legacy_cm_workflows_at_ref(eff_gh, repo, base_sha, timeout=timeout)
                    if wf_scan_err is not None:
                        repo_err = wf_scan_err
                    elif not has_legacy_wf:
                        zero_workflow_mode = True
                        file_rows.append({"path": policy_spec.POLICY_SPEC_PATH, "state": "up_to_date", "mode": "cloud_zero_workflow"})
        if repo_err is not None: planned.append(({"repo": repo, "status": "error", "files": file_rows, "applied": False, "error": repo_err}, base_sha, [])); continue  # noqa: E701, E702
        thin_states = {f["state"] for f in file_rows if f["state"] in {"up_to_date", "needs_upgrade"}}
        status = "needs_upgrade" if "needs_upgrade" in thin_states else ("up_to_date" if "up_to_date" in thin_states else "non_thin_or_missing")
        if status == "needs_upgrade":
            caller_contracts.extend(repo_contracts)
            need_upstream_commit = need_upstream_commit or repo_pin_upgrade
        row_entry: dict[str, Any] = {"repo": repo, "default_branch": default_branch, "status": status, "files": file_rows, "applied": False}
        if zero_workflow_mode:
            row_entry["mode"] = "cloud_zero_workflow"
        planned.append((row_entry, base_sha, updates))
    if apply and (caller_contracts or need_upstream_commit): _verify_upstream_reusables(upstream_gh, resolved_ref, caller_contracts, timeout=timeout)  # noqa: E701
    results = []
    for row, base_sha, updates in planned:
        if apply and row["status"] == "needs_upgrade":
            try: row.update(eff_apply(row["repo"], row["default_branch"], base_sha, resolved_ref, clean_builder, updates, timeout=timeout, gh_api=eff_gh))  # noqa: E701
            except (ValueError, runners.RunnerError) as exc: row.update({"status": "error", "applied": False, "error": str(exc)})  # noqa: E701
        results.append(row)
    summary = {"total": len(results), "up_to_date": sum(r["status"] == "up_to_date" for r in results), "needs_upgrade": sum(r["status"] == "needs_upgrade" for r in results), "non_thin_or_missing": sum(r["status"] == "non_thin_or_missing" for r in results), "applied": sum(bool(r.get("applied")) for r in results), "errors": sum(r["status"] == "error" for r in results)}
    return {"schema_version": FLEET_UPGRADE_SCHEMA, "mode": "apply" if apply else "dry_run", "target_ref": resolved_ref, "builder": clean_builder, "repos": results, "summary": summary}
def render_fleet_upgrade_text(payload: Mapping[str, Any]) -> str:
    s = payload["summary"]
    return "\n".join([f"Code Mower fleet upgrade ({payload['mode']}, target: {payload['target_ref']})", f"Repos: {s['total']} total, {s['up_to_date']} up_to_date, {s['needs_upgrade']} needs_upgrade, {s['non_thin_or_missing']} non_thin_or_missing, {s['applied']} applied, {s['errors']} errors", *(f"- {r['status']} {r['repo']}" + (f" -> PR {r.get('pr_url') or ('#' + str(r.get('pr_number')))}" if r.get("applied") else (f" ({r['error']})" if r.get("error") else (" (zero-workflow Cloud Gate)" if r.get("mode") == "cloud_zero_workflow" else ""))) for r in payload["repos"])]) + "\n"
def main_fleet(argv: Sequence[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args[:1] == ["doctor"]: return main(raw_args[1:])  # noqa: E701
    if raw_args[:1] == ["heartbeat"]:
        from . import fleet_heartbeat
        return fleet_heartbeat.main(raw_args[1:])
    p = argparse.ArgumentParser(prog="code-mower fleet", description="Manage fleet config, fleet doctor audits, heartbeats, and thin-caller workflow upgrades.")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", add_help=False, help="Run `code-mower doctor --fleet` checks.")
    sub.add_parser("heartbeat", add_help=False, help="Run a daily transition-only fleet health heartbeat.")
    init_p = sub.add_parser("init-config", aliases=["config"], help="Write ~/.config/code-mower/fleet.json (0600) for zero-flag fleet commands.")
    for flags, kw in ((("--repos", "--fleet-repos"), {"dest": "repos", "action": "append", "default": None}), (("--worker-host",), {"default": None, "help": "SSH host (or 'local') for the audit worker daemon."}), (("--runners-host",), {"default": None, "help": "Deprecated alias for --worker-host (writes legacy runners_host when used alone)."}), (("--cloud-gate-url",), {"default": None}), (("--gate-app-slug",), {"default": None}), (("--fleet-config",), {"type": Path, "default": None}), (("--force",), {"action": "store_true"}), (("--json",), {"action": "store_true"})):
        init_p.add_argument(*flags, **kw)
    upg_p = sub.add_parser("upgrade", help="Inspect or apply thin-caller workflow pin upgrades across fleet repos.")
    for flags, kw in ((("--target-ref",), {"default": None}), (("--fleet-repos",), {"action": "append", "default": None}), (("--fleet-config",), {"type": Path, "default": None}), (("--apply",), {"action": "store_true"}), (("--builder",), {"default": None}), (("--timeout", "--http-timeout"), {"dest": "timeout", "type": float, "default": DEFAULT_TIMEOUT}), (("--json",), {"action": "store_true"})):
        upg_p.add_argument(*flags, **kw)
    args = p.parse_args(raw_args)
    if args.command in {"init-config", "config"}:
        try: cfg_path, cfg_data = init_fleet_config(repos=args.repos, worker_host=args.worker_host, runners_host=args.runners_host, cloud_gate_url=args.cloud_gate_url, gate_app_slug=args.gate_app_slug, fleet_config=args.fleet_config, force=bool(args.force))  # noqa: E701
        except (ValueError, OSError, runners.RunnerError) as exc:
            print(json.dumps({"status": STATUS_FAIL, "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
            return 1
        print(json.dumps({"status": STATUS_PASS, "path": str(cfg_path), "config": cfg_data}, indent=2, sort_keys=True) if args.json else f"Wrote fleet config: {cfg_path} ({len(cfg_data['repos'])} repo(s))\n", end="\n" if args.json else "")
        return 0
    if args.command == "upgrade":
        try: payload = run_fleet_upgrade(target_ref=args.target_ref, fleet_repos=args.fleet_repos, fleet_config=args.fleet_config, apply=bool(args.apply), builder=args.builder, timeout=float(args.timeout))  # noqa: E701
        except (ValueError, runners.RunnerError) as exc:
            print(json.dumps({"schema_version": FLEET_UPGRADE_SCHEMA, "status": STATUS_FAIL, "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
            return 1
        print(json.dumps(payload, indent=2, sort_keys=True) if args.json else render_fleet_upgrade_text(payload), end="\n" if args.json else "")
        return 1 if payload["summary"]["errors"] else 0
    raise AssertionError(f"unhandled fleet command: {args.command}")
