"""Deterministic fleet consistency audit for `code-mower doctor --fleet` (#1159)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from dataclasses import dataclass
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

from . import __version__, agent_sync_rules, runners, self_update
from .doctor_checks import detect_repo_slug
from .doctor_checks.github_api import _sanitized_http_status
from .doctor_checks.github_branch import DEFAULT_GATE_STATUS_CONTEXT, GITHUB_ACTIONS_APP_ID
from .doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_SKIP, STATUS_WARN, DoctorCheck
from .self_update import _parse_version, validate_version

SCHEMA_VERSION, UPSTREAM_REPO = "code_mower.doctor_fleet.v1", "codemower-ai/code-mower"
DEFAULT_TIMEOUT, MAX_TIMEOUT, MAX_CONFIG_BYTES, MAX_HTTP_BYTES, MAX_FILE_BYTES, MAX_API_PAGES, MAX_COMPARE_CHECKS, MAX_WORKFLOW_FILES = 5.0, 60.0, 128 * 1024, 512 * 1024, 512 * 1024, 5, 20, 25
CONSISTENT_REPO_VARS, RETIRED_REPO_VARS = ("CODE_MOWER_DECISION_AUTHORITIES", "CODE_MOWER_OWNER_LOGIN"), ("CODE_MOWER_CANDIDATE_RUN_ID",)
STANDALONE_PIN_PATH, RELEASE_FACTS_CANDIDATES = "tools/code_mower_standalone_pin.env", ("release-facts.json", "src/data/release-facts.json", "data/release-facts.json", "public/release-facts.json", "src/lib/release-facts.generated.js")
MAX_CLOSED_PR_PAGES = MAX_API_PAGES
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
GhApiFn, HttpProbeFn, RulesCheckFn, RunnerStatusFn, PruneBranchFn = Callable[..., tuple[Any | None, int | None, str | None]], Callable[[str, float], tuple[int | None, str, str | None]], Callable[[], tuple[Mapping[str, Any], int]], Callable[[str, str, float], Mapping[str, Any]], Callable[[str, str, str, float, str], str | None]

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
def _load_fleet_config(*, fleet_config: Path | None, env: Mapping[str, str], home: Path | None) -> tuple[dict[str, Any], DoctorCheck | None]:
    path = fleet_config if fleet_config is not None else ((Path(r).expanduser() / "fleet.json") if (r := str(env.get("CODE_MOWER_CONFIG_DIR") or "").strip()) else ((Path(x).expanduser() / "code-mower" / "fleet.json") if (x := str(env.get("XDG_CONFIG_HOME") or "").strip()) else ((home if home is not None else Path.home()) / ".config" / "code-mower" / "fleet.json")))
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
def _default_gh_api(endpoint: str, *, method: str = "GET", timeout: float = DEFAULT_TIMEOUT, hostname: str = "github.com", env: Mapping[str, str] | None = None) -> tuple[Any | None, int | None, str | None]:
    if not (gh_path := shutil.which("gh")): return None, None, "gh CLI not found on PATH"  # noqa: E701
    try:
        proc = subprocess.run([gh_path, "api", "--hostname", runners.validate_host(hostname), *(["-X", method] if method != "GET" else ()), endpoint], shell=False, capture_output=True, text=True, check=False, timeout=timeout, env=dict(env) if env is not None else None)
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
        return subprocess.run([f"ConnectTimeout={max(1, min(int(timeout), 10))}" if a.startswith("ConnectTimeout=") else a for a in argv], **{**kw, "timeout": timeout})
    try: return runners.run_runners_status(host=(None if host == "local" else host), current_version=target_version, env=env, home=home, run=(_bounded_run if host != "local" else None))  # noqa: E701
    except runners.RunnerError as exc: return {"ok": False, "host": host, "error": str(exc)}  # noqa: E701
def _gh_paginated(gh_api: GhApiFn, endpoint: str, *, timeout: float, item_key: str | None = None, max_pages: int = MAX_API_PAGES) -> tuple[list[Any] | None, bool, str | None]:
    items, sep = [], ("&" if "?" in endpoint else "?")
    for page in range(1, max_pages + 1):
        payload, _, err = gh_api(f"{endpoint}{sep}per_page=100&page={page}", timeout=timeout)
        batch = payload.get(item_key) if (err is None and item_key and isinstance(payload, Mapping)) else payload
        if err is not None or not isinstance(batch, list): return None, False, err or "unexpected API payload shape"  # noqa: E701
        items.extend(batch)
        if len(batch) < 100: return items, False, None  # noqa: E701
    return items, True, None
def _fetch_file(gh_api: GhApiFn, repo: str, path: str, *, timeout: float) -> tuple[str | None, int | None, str | None]:
    payload, status, err = gh_api(f"repos/{repo}/contents/{url_parse.quote(path, safe='/')}", timeout=timeout)
    if err is not None or isinstance(payload, str): return (payload[:MAX_FILE_BYTES], 200, None) if err is None else (None, status, err)  # noqa: E701
    if not isinstance(payload, Mapping) or not isinstance(raw := payload.get("content"), str): return None, status, "missing or invalid file content"  # noqa: E701
    if payload.get("encoding") != "base64": return raw[:MAX_FILE_BYTES], 200, None  # noqa: E701
    with suppress(ValueError, UnicodeEncodeError):
        decoded = base64.b64decode(raw.encode("ascii"), validate=False)
        return (None, status, "file exceeds size limit") if len(decoded) > MAX_FILE_BYTES else (decoded.decode("utf-8", errors="replace"), 200, None)
    return None, status, "invalid base64 content"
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
def _evaluate_pins(repo: str, pins: Sequence[Mapping[str, str | None]], read_errors: Mapping[str, str], target_ver: str, target_sha: str | None) -> DoctorCheck:
    cname, safe_ref = f"fleet.repo.{repo}.version_pin", (lambda r: r if (_SHA40_RE.fullmatch(r) or _norm_ver(r) is not None) else "<redacted>")
    safe_pins = [{"source": str(p.get("source") or ""), "ref": safe_ref(str(p.get("ref") or "")), "comment": _norm_ver(p.get("comment")), "kind": str(p.get("kind") or "version")} for p in pins]
    if read_errors: return DoctorCheck(cname, STATUS_FAIL, f"unreadable pin file(s): {', '.join(f'{k} ({v})' for k, v in read_errors.items())}", detail={"repo": repo, "read_errors": dict(read_errors), "pins": safe_pins})  # noqa: E701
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
_JS_OBJ_PREV = frozenset({("punct", "="), ("punct", ","), ("punct", "("), ("punct", "["), ("ternary_colon", ":"), ("tpl_head", "${"), ("ident", "return"), ("ident", "default"), ("ident", "throw"), ("ident", "new"), ("ident", "delete"), ("ident", "typeof"), ("ident", "void"), ("ident", "in"), ("ident", "instanceof")})
_JS_REGEX_PREV = _JS_OBJ_PREV | frozenset({("punct", ":"), ("punct", ";"), ("punct", "{"), ("ctrl_rparen", ")"), ("block_rbrace", "}"), ("arrow", "=>"), ("ident", "case"), ("ident", "else"), ("ident", "do")})
_JS_CTRL_PAREN_KW = frozenset({"if", "while", "for", "with"})


def _tokenize_js(text: str) -> list[tuple[str, str]] | None:
    text, tokens, paren_kind, brace_obj, tpl_braces, pending_fn_expr, tern_stack, i = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u2028", "\n").replace("\u2029", "\n"), [], [], [], [], False, [[0, ""]], 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace(): i += 1  # noqa: E701
        elif ch == "/" and i + 1 < n and text[i + 1] == "/": i = n if (end := text.find("\n", i + 2)) == -1 else end + 1  # noqa: E701
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            if (end := text.find("*/", i + 2)) == -1: return None  # noqa: E701
            i = end + 2
        elif ch == "/" and tokens and tokens[-1] in {("ident", "await"), ("ident", "yield")}: return None  # noqa: E701
        elif ch == "/" and (not tokens or tokens[-1][0] == "op" or tokens[-1] in _JS_REGEX_PREV or (len(tokens) >= 2 and tokens[-1] == ("ident", "of") and tern_stack[-1][1] == "for" and (tokens[-2][0] == "prop" or tokens[-2] in {("punct", "]"), ("punct", "}")} or (tokens[-2][0] == "ident" and tokens[-2] not in _JS_REGEX_PREV and tokens[-2][1] not in {"const", "let", "var"})))):
            j, in_cls = i + 1, False
            while j < n:
                if text[j] == "\\":
                    if j + 1 >= n or text[j + 1] == "\n": return None  # noqa: E701
                    j += 2
                elif text[j] == "\n": return None  # noqa: E701
                elif text[j] == "[" and not in_cls: in_cls, j = True, j + 1  # noqa: E701
                elif text[j] == "]" and in_cls: in_cls, j = False, j + 1  # noqa: E701
                elif text[j] == "/" and not in_cls: break  # noqa: E701
                else: j += 1  # noqa: E701
            if j >= n: return None  # noqa: E701
            j += 1
            while j < n and text[j].isalpha(): j += 1  # noqa: E701
            tokens.append(("regex", text[i:j]))
            i = j
        elif ch in {'"', "'"}:
            j = i + 1
            while j < n:
                if text[j] == "\\": j += 2  # noqa: E701
                elif text[j] == ch: break  # noqa: E701
                elif text[j] == "\n": return None  # noqa: E701
                else: j += 1  # noqa: E701
            if j >= n: return None  # noqa: E701
            tokens.append(("string", text[i : j + 1])); i = j + 1  # noqa: E702
        elif ch == "`" or (ch == "}" and tpl_braces and len(brace_obj) - 1 == tpl_braces[-1]):
            if ch == "}":
                pending_fn_expr = False; tpl_braces.pop(); brace_obj.pop()  # noqa: E702
                if len(tern_stack) > 1: tern_stack.pop()  # noqa: E701
            j = i + 1
            while j < n:
                if text[j] == "\\": j += 2  # noqa: E701
                elif text[j] == "`": tokens.append(("template" if ch == "`" else "template_part", text[i : j + 1])); i = j + 1; break  # noqa: E701, E702
                elif text[j] == "$" and j + 1 < n and text[j + 1] == "{":
                    tpl_braces.append(len(brace_obj)); brace_obj.append(False); tern_stack.append([0, "${"]); tokens.append(("tpl_head", "${")); i = j + 2; break  # noqa: E702
                else: j += 1  # noqa: E701
            else: return None  # noqa: E701
        elif ch.isdigit():
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in {".", "_"}): j += 1  # noqa: E701
            tokens.append(("number", text[i:j])); i = j  # noqa: E702
        elif ch.isalpha() or ch in {"_", "$"}:
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in {"_", "$"}): j += 1  # noqa: E701
            word, is_prop = text[i:j], bool(tokens) and tokens[-1] in {("punct", "."), ("punct", "?.")}
            if not is_prop and word in {"function", "class"}:
                prev = tokens[-2] if (word == "function" and len(tokens) >= 2 and tokens[-1] == ("ident", "async")) else (tokens[-1] if tokens else ("", ""))
                pending_fn_expr = prev != ("ident", "default") and (prev[0] == "op" or prev in _JS_OBJ_PREV or (prev == ("punct", ":") and bool(brace_obj) and brace_obj[-1]))
            tokens.append(("prop" if is_prop else "ident", word)); i = j  # noqa: E702
        elif ch == "=" and i + 1 < n and text[i + 1] == ">": tokens.append(("arrow", "=>")); i += 2  # noqa: E701, E702
        elif ch in {"+", "-"} and i + 1 < n and text[i + 1] == ch:
            prev = tokens[-1] if tokens else ("", "")
            is_val = prev[0] in {"number", "string", "template", "template_part", "regex", "prop"} or prev in {("punct", ")"), ("punct", "]")} or (prev[0] == "ident" and prev not in _JS_REGEX_PREV)
            tokens.append(("postfix" if is_val else "op", ch + ch))
            i += 2
        elif ch == "(" or ch == ")":
            if ch == "(":
                is_for = bool(tokens) and (tokens[-1] == ("ident", "for") or (len(tokens) >= 2 and tokens[-2:] == [("ident", "for"), ("ident", "await")]))
                pk = "fn_expr" if pending_fn_expr else ("for" if is_for else ("ctrl" if (tokens and tokens[-1][0] == "ident" and tokens[-1][1] in _JS_CTRL_PAREN_KW) else "expr"))
                pending_fn_expr = False; paren_kind.append(pk); tern_stack.append([0, pk]); tokens.append(("punct", "("))  # noqa: E702
            else:
                if not paren_kind or tern_stack[-1][1] not in {"expr", "ctrl", "for", "fn_expr"}: return None  # noqa: E701
                pk = paren_kind.pop(); tern_stack.pop()  # noqa: E702
                tokens.append(("ctrl_rparen" if pk in {"ctrl", "for"} else ("fn_expr_rparen" if pk == "fn_expr" else "punct"), ")"))
            i += 1
        elif ch == "{" or ch == "}":
            was_fn_expr, pending_fn_expr = pending_fn_expr, False
            if ch == "{":
                prev = tokens[-1] if tokens else ("", "")
                if prev in {("ident", "await"), ("ident", "yield")}: return None  # noqa: E701
                brace_obj.append(was_fn_expr or prev == ("fn_expr_rparen", ")") or prev[0] == "op" or prev in _JS_OBJ_PREV or (prev == ("punct", ":") and bool(brace_obj) and brace_obj[-1]))
                tern_stack.append([0, "{"]); tokens.append(("punct", "{"))  # noqa: E702
            else:
                if not brace_obj or tern_stack[-1][1] != "{": return None  # noqa: E701
                tern_stack.pop(); tokens.append(("punct" if brace_obj.pop() else "block_rbrace", "}"))  # noqa: E702
            i += 1
        elif ch == "[" or ch == "]":
            if ch == "[": tern_stack.append([0, "["])  # noqa: E701
            elif tern_stack[-1][1] == "[": tern_stack.pop()  # noqa: E701
            else: return None  # noqa: E701
            tokens.append(("punct", ch)); i += 1  # noqa: E702
        elif ch == "?":
            if i + 1 < n and (text[i + 1] == "?" or (text[i + 1] == "." and (i + 2 >= n or not text[i + 2].isdigit()))): tokens.append(("op" if text[i + 1] == "?" else "punct", text[i : i + 2])); i += 2  # noqa: E701, E702
            elif i + 1 < n and text[i + 1] == ":": tokens.append(("punct", "?")); i += 1  # noqa: E701, E702
            else: tern_stack[-1][0] += 1; tokens.append(("op", "?")); i += 1  # noqa: E701, E702
        elif ch == ":" and tern_stack[-1][0] > 0: tern_stack[-1][0] -= 1; tokens.append(("ternary_colon", ":")); i += 1  # noqa: E701, E702
        elif ch == "\\": return None  # noqa: E701
        else:
            if ch == ";": pending_fn_expr, tern_stack[-1][0] = False, 0  # noqa: E701
            tokens.append(("punct" if ch in "=:,;." else "op", ch)); i += 1  # noqa: E702
    return None if (tpl_braces or paren_kind or brace_obj or len(tern_stack) > 1) else tokens


def _unescape_js_str(inner: str) -> str:
    return inner if "\\" not in inner else re.sub(r"\\(?:u\{([0-9a-fA-F]+)\}|u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|(\n)|(.))", lambda m: "" if m.group(4) else (chr(int(h, 16)) if (h := m.group(1) or m.group(2) or m.group(3)) and int(h, 16) <= 0x10FFFF else {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}.get(m.group(5) or "", m.group(5) or "")), inner)


def _is_js_compound_assign(tokens: list[tuple[str, str]], pos: int) -> bool:
    if pos >= (n := len(tokens)): return False  # noqa: E701
    return tokens[pos][0] == "postfix" or (tokens[pos][0] == "op" and ((pos + 1 < n and tokens[pos + 1] == ("punct", "=") and tokens[pos][1] not in {"!", "<", ">"}) or (pos + 2 < n and tokens[pos + 1] == tokens[pos] and tokens[pos + 2] == ("punct", "="))))


def _parse_js_release_facts(rf_path: str, rf_text: str) -> tuple[list[tuple[str, str]], str | None]:
    if (tokens := _tokenize_js(rf_text)) is None:
        return [], "unterminated or unsupported JS syntax"
    items, parsed_keys, shorthand_keys, n = [], set(), set(), len(tokens)
    f_diff, d_diff, c_diff, bstack = [0] * (n + 1), [0] * (n + 1), [0] * (n + 1), []
    for k, tok in enumerate(tokens):
        if tok in {("punct", "{"), ("punct", "[")}: bstack.append(k)  # noqa: E701
        elif tok in {("punct", "}"), ("block_rbrace", "}"), ("punct", "]")} and bstack:
            s = bstack.pop()
            if tok[1] == "}" and k + 1 < n and tokens[k + 1] == ("ident", "from"): f_diff[s] += 1; f_diff[k + 1] -= 1  # noqa: E701, E702
            if tok[1] == "]" and k + 1 < n and (tokens[k + 1] in {("punct", ":"), ("punct", "(")} or (tokens[k + 1] == ("punct", "=") and (k + 2 >= n or tokens[k + 2] != ("punct", "="))) or _is_js_compound_assign(tokens, k + 1)): c_diff[s] += 1; c_diff[k + 1] -= 1  # noqa: E701, E702
            if k + 1 < n and tokens[k + 1] == ("punct", "=") and (k + 2 >= n or tokens[k + 2] != ("punct", "=")) and (tok[1] == "}" or s == 0 or tokens[s - 1] in {("ident", "const"), ("ident", "let"), ("ident", "var"), ("punct", ";"), ("punct", "("), ("punct", ","), ("punct", "{"), ("punct", ":"), ("punct", "="), ("block_rbrace", "}")}): d_diff[s] += 1; d_diff[k + 1] -= 1  # noqa: E701, E702
    from_brace, destr, comp_br, fc, dc, cc = [False] * n, [False] * n, [False] * n, 0, 0, 0
    for k in range(n): fc += f_diff[k]; dc += d_diff[k]; cc += c_diff[k]; from_brace[k], destr[k], comp_br[k] = fc > 0, dc > 0, cc > 0  # noqa: E701, E702
    for i, (kind, raw_tok) in enumerate(tokens):
        prev, nxt = (tokens[i - 1] if i > 0 else ("", "")), (tokens[i + 1] if i + 1 < n else ("", ""))
        if kind in {"ident", "prop"} and raw_tok in _JS_TRACKED_KEYS:
            if destr[i] or comp_br[i] or (prev == ("punct", ",") and nxt == ("punct", ";")) or prev in {("ident", "as"), ("ident", "function"), ("ident", "class"), ("op", "++"), ("op", "--")} or _is_js_compound_assign(tokens, i + 1) or (nxt == ("punct", "(") and prev in {("ident", "get"), ("ident", "set"), ("ident", "async"), ("op", "*"), ("punct", "{"), ("punct", ",")}): return [], f"unparsed {raw_tok} declaration"  # noqa: E701
            key, is_decl_kw, j = raw_tok, prev in {("ident", "const"), ("ident", "let"), ("ident", "var")}, i + 1
            is_assign = nxt == ("punct", "=") and (i + 2 >= n or tokens[i + 2] != ("punct", "="))
            if not (is_decl_kw or is_assign or (nxt == ("punct", ":") and prev in {("punct", "{"), ("punct", ",")})):
                if prev in {("punct", "{"), ("punct", ",")} and nxt in {("punct", "}"), ("block_rbrace", "}"), ("punct", ",")}:
                    if from_brace[i]: return [], f"unparsed {raw_tok} declaration"  # noqa: E701
                    shorthand_keys.add(raw_tok)
                continue
        elif kind in {"string", "template"} and (inner := _unescape_js_str(raw_tok[1:-1])) in _JS_TRACKED_KEYS:
            if (kind == "string" and (prev == ("ident", "as") or (from_brace[i] and prev in {("punct", "{"), ("punct", ",")} and nxt in {("punct", "}"), ("block_rbrace", "}"), ("punct", ",")}))) or (nxt == ("punct", "(") and prev in {("ident", "get"), ("ident", "set"), ("ident", "async"), ("op", "*"), ("punct", "{"), ("punct", ",")}) or (comp_br[i] and not (prev == ("punct", "[") and nxt == ("punct", "]"))): return [], f"unparsed {inner} declaration"  # noqa: E701
            if nxt == ("punct", ":") and prev in {("punct", "{"), ("punct", ",")}:
                key, is_decl_kw, j = inner, False, i + 1
            elif prev == ("punct", "[") and nxt == ("punct", "]") and i + 2 < n:
                if _is_js_compound_assign(tokens, i + 2) or tokens[i + 2] == ("punct", "("): return [], f"unparsed {inner} declaration"  # noqa: E701
                if tokens[i + 2] == ("punct", ":") or (tokens[i + 2] == ("punct", "=") and (i + 3 >= n or tokens[i + 3] != ("punct", "="))): key, is_decl_kw, j = inner, False, i + 2  # noqa: E701
                else: continue  # noqa: E701
            else: continue  # noqa: E701
        else: continue  # noqa: E701
        if is_decl_kw and j < n and tokens[j] == ("punct", ":"):
            while j < n and tokens[j] not in {("punct", "="), ("punct", ";"), ("punct", ",")}: j += 1  # noqa: E701
        if j >= n or tokens[j] not in {("punct", "="), ("punct", ":")} or j + 1 >= n or tokens[j + 1][0] != "string":
            return [], f"unparsed {key} declaration"
        after = j + 2 + (2 if (j + 3 < n and tokens[j + 2] == ("ident", "as") and tokens[j + 3] == ("ident", "const")) else 0)
        if after < n and tokens[after] not in {("punct", ";"), ("punct", ","), ("punct", "}"), ("block_rbrace", "}"), ("ident", "export"), ("ident", "const"), ("ident", "let"), ("ident", "var")}:
            return [], f"unparsed {key} declaration"
        val = _unescape_js_str(tokens[j + 1][1][1:-1]).strip()
        if key == "CODE_MOWER_CLIENT_PACKAGE_SPEC":
            val = pm.group(1) if (pm := _JS_PKG_SPEC_RE.fullmatch(val)) else ""
        items.append((f"{rf_path}:{key}", val)); parsed_keys.add(key)  # noqa: E702
    if missing := sorted(shorthand_keys - parsed_keys): return [], f"unparsed {missing[0]} declaration"  # noqa: E701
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
        drifted.extend([f"{rf_path} missing version field"] if not rf_items else [f"{lb} ({safe_ver(v)} != v{target_ver})" for lb, v in rf_items if (observed.__setitem__(lb, safe_ver(v)) or not (n := _norm_ver(v)) or not _vers_equal(n, target_ver))])
        break
    detail = {"repo": repo, "target_version": target_ver, "observed": observed, "drifted": drifted, "release_facts_found": rf_found, **({"release_facts_path": rf_found_path} if rf_found_path else {})}
    return DoctorCheck(cname, STATUS_FAIL, f"web metadata drift: {', '.join(drifted)}", detail=detail, remediation="Sync package.json codemower.publicClient.version and release-facts with the latest release.") if drifted else (DoctorCheck(cname, STATUS_PASS, f"web metadata aligned at v{target_ver}", detail=detail) if rf_found else DoctorCheck(cname, STATUS_WARN, f"package.json aligned at v{target_ver}, but no release-facts file found", detail=detail))
def _yaml_job_comments(text: str) -> dict[tuple[str, str], str]:
    root, lines = yaml.compose(text, Loader=yaml.BaseLoader), text.splitlines()
    mget = lambda n, k: next((v for kn, v in n.value if isinstance(kn, yaml.ScalarNode) and kn.value == k), None) if isinstance(n, yaml.MappingNode) else None  # noqa: E731
    jobs = mget(root, "jobs")
    return {(jk.value, fld): m.group(1) for jk, jv in (jobs.value if isinstance(jobs, yaml.MappingNode) else ()) if isinstance(jk, yaml.ScalarNode) for fld, nd in (("uses", mget(jv, "uses")), ("runtime_ref", mget(mget(jv, "with"), "runtime_ref"))) if isinstance(nd, yaml.ScalarNode) and nd.end_mark.line < len(lines) and (m := re.match(r"^[ \t]*#[ \t]*(\S+)", lines[nd.end_mark.line][nd.end_mark.column:]))}
def _scan_closed_prs_for_branches(gh_api: GhApiFn, repo: str, default_branch: str, candidate_pairs: set[tuple[str, str]], *, timeout: float, max_pages: int = MAX_CLOSED_PR_PAGES) -> tuple[dict[tuple[str, str], str], int, int, bool, str | None]:
    if not candidate_pairs: return {}, 0, 0, False, None  # noqa: E701
    merged_commits, scanned_prs, pages_scanned, truncated = {}, 0, 0, False
    for page in range(1, max_pages + 1):
        batch, _, err = gh_api(f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=100&page={page}", timeout=timeout)
        if err is not None or not isinstance(batch, list): return merged_commits, scanned_prs, pages_scanned, False, err or "unexpected API payload shape"  # noqa: E701
        pages_scanned, scanned_prs = pages_scanned + 1, scanned_prs + len(batch)
        for pr in batch:
            if isinstance(pr, Mapping) and pr.get("merged_at") and isinstance(head := pr.get("head"), Mapping) and isinstance(base := pr.get("base"), Mapping) and str(base.get("ref") or "") == default_branch and isinstance(hrepo := head.get("repo"), Mapping) and str(hrepo.get("full_name") or "").lower() == repo.lower() and (href := str(head.get("ref") or "")) and _SHA40_RE.fullmatch(hsha := str(head.get("sha") or "").lower()) and _SHA40_RE.fullmatch(msha := str(pr.get("merge_commit_sha") or "").lower()):
                merged_commits.setdefault((href, hsha), msha)
        if candidate_pairs.issubset(merged_commits) or len(batch) < 100: break  # noqa: E701
        if page == max_pages: truncated = True  # noqa: E701
    return merged_commits, scanned_prs, pages_scanned, truncated, None


def _inspect_repo(repo: str, *, target_ver: str, target_sha: str | None, prune_merged_branches: bool, timeout: float, gh_host: str, gh_api: GhApiFn, prune_branch: PruneBranchFn) -> dict[str, Any]:
    checks: list[DoctorCheck] = []
    def _add(suffix: str, st: str, msg: str, **kw: Any) -> None:
        checks.append(DoctorCheck(f"fleet.repo.{repo}.{suffix}", st, msg, **kw))
    meta, _, meta_err = gh_api(f"repos/{repo}", timeout=timeout)
    if meta_err is not None or not isinstance(meta, Mapping):
        _add("access", STATUS_FAIL, f"cannot inspect {repo}: {meta_err or 'invalid response'}", detail={"repo": repo})
        return {"repo": repo, "checks": checks, "vars": None, "vars_error": meta_err or "repo metadata unavailable"}
    default_branch, owner_login, has_forks, pins, pin_errs = str(meta.get("default_branch") or "main"), repo.split("/", 1)[0], (bool(meta.get("fork")) or int(meta.get("forks_count") or 0) > 0), [], {}
    clone_host = (url_parse.urlsplit(str(meta.get("clone_url") or meta.get("html_url") or "")).hostname or "").lower()
    wf_entries, wf_st, wf_err = gh_api(f"repos/{repo}/contents/.github/workflows", timeout=timeout)
    all_wf = sorted(str(e["path"]) for e in wf_entries if isinstance(e, Mapping) and e.get("type") == "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml"))) if (wf_err is None and isinstance(wf_entries, list)) else []
    if (wf_err is not None and wf_st != 404) or len(all_wf) > MAX_WORKFLOW_FILES:
        pin_errs[".github/workflows"] = wf_err if (wf_err is not None and wf_st != 404) else f"workflow count ({len(all_wf)}) exceeds scan limit ({MAX_WORKFLOW_FILES})"
    for path in [*all_wf[:MAX_WORKFLOW_FILES], STANDALONE_PIN_PATH]:
        text, st_code, err = _fetch_file(gh_api, repo, path, timeout=timeout)
        if err is not None and (st_code != 404 or path != STANDALONE_PIN_PATH):
            pin_errs[path] = err
        elif err is None and text is not None:
            non_cmt = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
            if path.endswith(".env"):
                if any(um.group("url").rstrip("/").lower() not in _UPSTREAM_URLS for um in _STANDALONE_URL_RE.finditer(non_cmt)):
                    pin_errs[f"{path}:source_url"] = "unexpected standalone repo URL"
                if _STANDALONE_OVR_RE.search(non_cmt):
                    pin_errs[f"{path}:standalone_override"] = "unpinned standalone command/path override"
                pins.extend({"source": path, "ref": m.group("ref"), "comment": None, "kind": "git_ref"} for m in _STANDALONE_REF_RE.finditer(non_cmt))
            else:
                try:
                    parsed_wf, job_cmts = yaml.load(text, Loader=yaml.BaseLoader), _yaml_job_comments(text)
                except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
                    pin_errs[path] = f"YAML parse error ({exc.__class__.__name__})"
                    continue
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
    if not pins and not pin_errs:
        py_text, py_st, py_err = _fetch_file(gh_api, repo, "pyproject.toml", timeout=timeout)
        if py_err is not None and py_st != 404:
            pin_errs["pyproject.toml"] = py_err
        elif py_err is None and py_text and _PYPROJECT_NAME_RE.search(py_text) and (m := _PYPROJECT_VER_RE.search(py_text)):
            pins.append({"source": "pyproject.toml", "ref": m.group(1), "comment": None})
    checks.extend([_evaluate_pins(repo, pins, pin_errs, target_ver, target_sha), _check_branch_protection(gh_api, repo, default_branch, timeout=timeout), *([w] if (w := _check_web_metadata(gh_api, repo, target_ver, timeout=timeout)) else [])])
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
        merged_commits, closed_prs_scanned, closed_pages_scanned, closed_trunc, closed_err = _scan_closed_prs_for_branches(gh_api, repo, default_branch, set(candidates), timeout=timeout)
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
        incomplete, conf_names = [*([f"closed PR lookup failed ({closed_err})"] if closed_err else []), *(["branch list truncated"] if br_trunc else []), *([f"{cmp_errors} compare call(s) failed"] if cmp_errors else []), *([f"{cmp_skipped} branch(es) exceeded compare cap"] if cmp_skipped else []), *([f"closed PR scan capped at {closed_prs_scanned} PR(s) across {closed_pages_scanned} page(s); {unconfirmed} candidate branch(es) unmatched"] if (closed_trunc and unconfirmed > 0) else [])], [n for n, _ in confirmed]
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
            _add("orphan_branches", st, msg, detail={"repo": repo, "confirmed_merged": conf_names, "squash_merged": squash_only, "pruned": [], "incomplete": incomplete, **scan_meta}, remediation="Rerun with --prune-merged-branches to delete ancestor-verified merged branches." if confirmed else None)
    return {"repo": repo, "checks": checks, "vars": repo_vars, "vars_error": vars_err}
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
def _check_runners(runners_host: str | None, *, target_ver: str, timeout: float, offline: bool, runner_status_fn: RunnerStatusFn | None, env: Mapping[str, str], home: Path | None) -> DoctorCheck:
    if not runners_host or (offline and runners_host != "local"): return DoctorCheck("fleet.runners", STATUS_SKIP, f"skipped remote runner host {runners_host} in --offline mode" if (runners_host and offline) else "skipped (pass --runners-host to audit self-hosted runners)")  # noqa: E701
    try:
        host = "local" if runners_host == "local" else runners.validate_host(runners_host)
        payload = runner_status_fn(host, target_ver, timeout) if runner_status_fn is not None else _default_runner_status(host, target_ver, timeout, env=env, home=home)
    except runners.RunnerError as exc:
        return DoctorCheck("fleet.runners", STATUS_FAIL, str(exc), detail={"host": runners_host})
    if payload.get("ok") is False:
        return DoctorCheck("fleet.runners", STATUS_FAIL, f"runner host {host} probe failed: {payload.get('error', 'unknown error')}", detail={"host": host})
    venv_ver, issues = _norm_ver(payload.get("venv_version")), list(payload.get("issues") or [])
    drifted = [f"{r.get('name', 'runner')}={rv}" for r in (payload.get("runners") or []) if isinstance(r, Mapping) and (rv := _norm_ver(r.get("venv_version"))) and not _vers_equal(rv, target_ver)]
    if not venv_ver or not _vers_equal(venv_ver, target_ver) or drifted:
        return DoctorCheck("fleet.runners", STATUS_FAIL, f"runner host {host} " + (f"venv version ({venv_ver or 'missing'}) != v{target_ver}" if (not venv_ver or not _vers_equal(venv_ver, target_ver)) else f"per-runner drift: {', '.join(drifted)}"), detail={"host": host, "venv_version": venv_ver, "target_version": target_ver, "drifted_runners": drifted, "issues": issues}, remediation=f"Run `code-mower runners upgrade{' --host ' + host if host != 'local' else ''} --target {target_ver}`.")
    non_cli = [str(i) for i in issues if "differs from CLI version" not in str(i)]
    return DoctorCheck("fleet.runners", STATUS_FAIL, f"runner host {host} reported {len(non_cli) or 1} issue(s)", detail={"host": host, "venv_version": venv_ver, "issues": non_cli or issues}) if (non_cli or (payload.get("healthy") is False and not issues)) else DoctorCheck("fleet.runners", STATUS_PASS, f"runner host {host} healthy at v{venv_ver} ({payload.get('runner_count', 0)} runner(s))", detail={"host": host, "venv_version": venv_ver, "runner_count": payload.get("runner_count", 0)})
def _check_cloud_gate(cloud_gate_url: str | None, *, timeout: float, offline: bool, http_probe: HttpProbeFn) -> list[DoctorCheck]:
    if not cloud_gate_url or offline: return [DoctorCheck("fleet.cloud_gate", STATUS_SKIP, "skipped Hosted Cloud Gate probe in --offline mode" if (cloud_gate_url and offline) else "skipped (pass --cloud-gate-url to probe Hosted Cloud Gate)")]  # noqa: E701
    try: base_url = _validate_cloud_gate_url(cloud_gate_url)  # noqa: E701
    except ValueError as exc: return [DoctorCheck("fleet.cloud_gate", STATUS_FAIL, str(exc))]  # noqa: E701
    checks: list[DoctorCheck] = []
    for path in ("livez", "readyz"):
        code, body, err = http_probe(url := f"{base_url}/{path}", timeout)
        healthy = err is None and code == 200 and isinstance(parsed := _json_or_none(body), Mapping) and parsed.get("schema") == CLOUD_GATE_HEALTH_SCHEMA and str(parsed.get("status") or "").strip().lower() == "ok" and not parsed.get("owner_action")
        checks.append(DoctorCheck(f"fleet.cloud_gate.{path}", STATUS_PASS, f"/{path} healthy (HTTP 200)", detail={"url": url, "http_status": code}) if healthy else DoctorCheck(f"fleet.cloud_gate.{path}", STATUS_FAIL, f"/{path} unhealthy ({err or (f'HTTP {code}' if code != 200 else ('invalid Cloud Gate health payload' if (not isinstance(parsed, Mapping) or parsed.get('schema') != CLOUD_GATE_HEALTH_SCHEMA) else f'status={parsed.get("status") or "unhealthy"}'))})", detail={"url": url, "http_status": code}))
    return checks
def run_fleet_doctor(*, fleet_repos: Sequence[str] | str | None = None, fleet_config: Path | None = None, prune_merged_branches: bool = False, runners_host: str | None = None, cloud_gate_url: str | None = None, target_version: str | None = None, offline: bool = False, timeout: float = DEFAULT_TIMEOUT, gh_api: GhApiFn | None = None, http_probe: HttpProbeFn | None = None, pypi_fetcher: Callable[[float], str] | None = None, rules_check_fn: RulesCheckFn | None = None, runner_status_fn: RunnerStatusFn | None = None, prune_branch_fn: PruneBranchFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: Path | None = None) -> FleetReport:
    started, eff_env, eff_http, gh_host = time.monotonic(), (os.environ if env is None else env), (_default_http_probe if http_probe is None else http_probe), runners.validate_host(str((os.environ if env is None else env).get("GH_HOST") or "github.com").strip() or "github.com")
    eff_gh, upstream_gh, eff_prune_fn = ((lambda ep, *, method="GET", timeout=DEFAULT_TIMEOUT: _default_gh_api(ep, method=method, timeout=timeout, hostname=gh_host, env=eff_env)) if gh_api is None else gh_api), ((lambda ep, *, method="GET", timeout=DEFAULT_TIMEOUT: _default_gh_api(ep, method=method, timeout=timeout, hostname="github.com", env={**eff_env, "GH_HOST": "github.com"})) if gh_api is None else gh_api), ((lambda r, b, s, t, h: _default_prune_branch(r, b, s, t, h, env=eff_env)) if prune_branch_fn is None else prune_branch_fn)
    if not math.isfinite(timeout) or timeout <= 0 or timeout > MAX_TIMEOUT or (offline and prune_merged_branches):
        raise ValueError("--prune-merged-branches cannot be combined with --offline" if (offline and prune_merged_branches) else f"--timeout must be a finite number between 0 and {int(MAX_TIMEOUT)} seconds")
    cfg, cfg_err = _load_fleet_config(fleet_config=fleet_config, env=eff_env, home=home)
    env_set = "CODE_MOWER_FLEET_REPOS" in eff_env
    explicit_empty, repos = (("repos" in cfg) or (fleet_repos is not None) or env_set), (_parse_repo_list(fleet_repos) if fleet_repos is not None else (_parse_repo_list(str(eff_env.get("CODE_MOWER_FLEET_REPOS") or "").strip()) if env_set else _parse_repo_list(cfg.get("repos"))))
    if not repos and not explicit_empty and cfg_err is None and not prune_merged_branches and (detected := detect_repo_slug(cwd or Path.cwd())):
        repos = [detected]
    eff_runners, eff_gate = (runners_host if runners_host is not None else (str(eff_env.get("CODE_MOWER_FLEET_RUNNERS_HOST") or cfg.get("runners_host") or "").strip() or None)), (cloud_gate_url if cloud_gate_url is not None else (str(eff_env.get("CODE_MOWER_CLOUD_GATE_URL") or cfg.get("cloud_gate_url") or "").strip() or None))
    target_ver, target_sha, target_check = _resolve_target_release(target_version=target_version, offline=offline, timeout=timeout, gh_api=upstream_gh, pypi_fetcher=pypi_fetcher)
    checks: list[DoctorCheck] = [*([cfg_err] if cfg_err else []), target_check]
    with ThreadPoolExecutor(max_workers=min(8, max(3, len(repos) + 3))) as pool:
        repo_futs = [] if offline else [pool.submit(_inspect_repo, repo, target_ver=target_ver, target_sha=target_sha, prune_merged_branches=(prune_merged_branches and cfg_err is None), timeout=timeout, gh_host=gh_host, gh_api=eff_gh, prune_branch=eff_prune_fn) for repo in repos]
        rules_fut, runners_fut, gate_fut = pool.submit(_check_agent_rules, rules_check_fn, env=eff_env, home=home, cwd=cwd), pool.submit(_check_runners, eff_runners, target_ver=target_ver, timeout=timeout, offline=offline, runner_status_fn=runner_status_fn, env=eff_env, home=home), pool.submit(_check_cloud_gate, eff_gate, timeout=timeout, offline=offline, http_probe=eff_http)
        repo_results = [f.result() for f in repo_futs]
        checks.extend(([DoctorCheck("fleet.repos", STATUS_SKIP, f"skipped {len(repos)} repo check(s) in --offline mode")] if (offline and repos) else ([DoctorCheck("fleet.repos", STATUS_WARN, "no fleet repos configured", remediation="Pass --fleet-repos owner/repo,owner/other-repo or configure fleet.json.")] if (not repos and cfg_err is None) else [])) + [c for res in repo_results for c in res["checks"]] + _evaluate_fleet_vars(repo_results) + [rules_fut.result(), runners_fut.result(), *gate_fut.result()])
    return FleetReport(target_ver, target_sha, tuple(repos), tuple(checks), int((time.monotonic() - started) * 1000))
def render_fleet_text(report: FleetReport) -> str:
    return "\n".join(["Code Mower doctor --fleet", f"Status: {report.status} (target: v{report.target_version}, repos: {len(report.repos)}, elapsed: {report.elapsed_ms / 1000:.2f}s)", f"Checks: {len(report.checks)} total, {report.passed} passed, {report.warnings} warnings, {report.failures} failed, {report.skipped} skipped", *(ln for c in report.checks for ln in (f"- {c.status.upper()} {c.name}: {c.message}", *([f"  remediation: {c.remediation}"] if c.remediation else [])))]) + "\n"
def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="code-mower doctor --fleet", description="Run a deterministic fleet consistency audit across repos, rules, runners, and Cloud Gate.")
    for flags, kw in ((("--fleet",), {"action": "store_true"}), (("--fleet-repos",), {"action": "append", "default": None}), (("--fleet-config",), {"type": Path, "default": None}), (("--prune-merged-branches",), {"action": "store_true"}), (("--runners-host",), {"default": None}), (("--cloud-gate-url",), {"default": None}), (("--target-version",), {"default": None}), (("--offline",), {"action": "store_true"}), (("--strict",), {"action": "store_true"}), (("--json",), {"action": "store_true"}), (("--timeout", "--http-timeout"), {"dest": "timeout", "type": float, "default": DEFAULT_TIMEOUT})):
        p.add_argument(*flags, **kw)
    args = p.parse_args(argv)
    try:
        report = run_fleet_doctor(fleet_repos=args.fleet_repos, fleet_config=args.fleet_config, prune_merged_branches=bool(args.prune_merged_branches), runners_host=args.runners_host, cloud_gate_url=args.cloud_gate_url, target_version=args.target_version, offline=bool(args.offline), timeout=float(args.timeout))
    except (ValueError, runners.RunnerError) as exc:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "mode": "doctor-fleet", "status": STATUS_FAIL, "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
        return 1
    print(json.dumps(report.as_dict(), indent=2, sort_keys=True) if args.json else render_fleet_text(report), end="\n" if args.json else "")
    return 1 if (report.failures or (args.strict and report.warnings)) else 0
