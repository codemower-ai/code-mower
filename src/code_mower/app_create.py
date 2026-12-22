"""1-click GitHub App Manifest wizard (`code-mower app create`)."""
from __future__ import annotations

import argparse, base64, html, http.client, ipaddress, json, os, re, secrets, shlex, shutil, stat, subprocess, sys, threading, time, webbrowser  # noqa: E401
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib import error as urlerror, parse as urlparse, request as urlrequest

from . import __version__, runners, worker, worker_service
from .github_app import auth as github_app_auth, profiles as github_app_profiles

SCHEMA_VERSION, DEFAULT_APP_NAME_PREFIX, DEFAULT_HOMEPAGE_URL = "code_mower.app_create.v1", "code-mower-gate", "https://github.com/codemower-ai/code-mower"
DEFAULT_PROFILE, PROFILE_CHOICES = "shadow", ("shadow", "active", "active_pr_ops")
DEFAULT_OUTPUT_REL, DEFAULT_CALLBACK_TIMEOUT_SECONDS, DEFAULT_HTTP_TIMEOUT_SECONDS = Path(".config/code-mower/cloud-gate.env"), 300.0, 20.0
GITHUB_WEB_BASE, GITHUB_API_BASE = "https://github.com", "https://api.github.com"
ENV_APP_ID, ENV_APP_SLUG, ENV_WEBHOOK_URL, ENV_MANIFEST_PERMISSIONS = "CODE_MOWER_GITHUB_APP_ID", "CODE_MOWER_GITHUB_APP_SLUG", "CODE_MOWER_GITHUB_APP_WEBHOOK_URL", "CODE_MOWER_GITHUB_APP_PERMISSIONS"
ENV_PRIVATE_KEY, ENV_PRIVATE_KEY_FILE = "CODE_MOWER_GITHUB_APP_PRIVATE_KEY", "CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE"
ENV_WEBHOOK_SECRET: str = "CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET"
CREDENTIAL_ENV_KEYS: tuple[str, ...] = (ENV_APP_ID, ENV_APP_SLUG, ENV_PRIVATE_KEY, ENV_WEBHOOK_SECRET)
SAVED_ENV_KEYS: tuple[str, ...] = (*CREDENTIAL_ENV_KEYS, ENV_WEBHOOK_URL, ENV_MANIFEST_PERMISSIONS)
_RAILWAY_CONFLICT_KEYS: tuple[str, ...] = (ENV_PRIVATE_KEY_FILE, "CODE_MOWER_GITHUB_APP_INSTALLATION_ID", "CODE_MOWER_GITHUB_APP_INSTALLATION_IDS")
_RAILWAY_PERM_KEYS: tuple[str, ...] = ("CODE_MOWER_GITHUB_APP_PROFILE", "CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE", "CODE_MOWER_GITHUB_APP_ACTIONS_READ", "CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ", "CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS", "CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE")
_ALLOWED_PERM_KEYS, _ALLOWED_PERM_LEVELS = frozenset({"actions", "checks", "contents", "issues", "metadata", "pull_requests", "statuses"}), frozenset({"read", "write"})
MANIFEST_BASE_EVENTS: tuple[str, ...] = ("check_run", "check_suite", "issue_comment", "pull_request", "pull_request_review", "status")

_MAX_APP_NAME_LEN, _MAX_PEM_BYTES, _MAX_SECRET_BYTES = 34, 32_768, 4096
_ORG_RE, _CODE_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z"), re.compile(r"\A[A-Za-z0-9._-]{1,256}\Z")
_HOST_LABEL_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_PEM_HEADER_RE, _PEM_FOOTER_RE = re.compile(r"\A-----" + r"BEGIN ((?:RSA )?PRIVATE KEY)" + r"-----\Z"), re.compile(r"\A-----" + r"END ((?:RSA )?PRIVATE KEY)" + r"-----\Z")
_LOCALHOST_HOSTS, _DARWIN_ROOT_SYMLINKS = frozenset({"localhost", "127.0.0.1", "::1"}), frozenset({Path("/var"), Path("/tmp")})

HttpPostFn, RunFn = Callable[[str, Mapping[str, str], float], tuple[int | None, bytes, str | None]], Callable[..., subprocess.CompletedProcess[str]]
BrowserFn, ReadyFn = Callable[[str], bool], Callable[[str], None]
class AppCreateError(RuntimeError):
    """Fail-closed error for `code-mower app create`."""
def _req(cond: object, msg: str, val: Any = None) -> Any:
    if not cond: raise AppCreateError(msg)  # noqa: E701
    return val
def _is_valid_webhook_host(host: str) -> bool:
    try: ipaddress.ip_address(host); return True  # noqa: E701, E702
    except ValueError: pass  # noqa: E701
    return 1 <= len(host) <= 253 and not host.startswith(".") and not host.endswith(".") and all(bool(_HOST_LABEL_RE.fullmatch(lbl)) for lbl in host.split("."))
def validate_webhook_url(raw: str, *, allow_insecure_localhost: bool = False) -> str:
    cleaned = raw.strip() if isinstance(raw, str) else ""
    _req(cleaned and "\\" not in cleaned and not any(ord(c) <= 32 or ord(c) >= 127 for c in cleaned), "webhook URL must be a valid non-empty printable ASCII URL")
    try:
        parsed = urlparse.urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc: raise AppCreateError("webhook URL is malformed or has an invalid port") from exc  # noqa: E701
    _req(parsed.username is None and parsed.password is None and not parsed.query and not parsed.fragment and parsed.hostname and _is_valid_webhook_host(parsed.hostname) and port != 0 and not parsed.netloc.endswith(":") and parsed.path == "/webhook", "webhook URL must target exact /webhook path with a valid hostname and without credentials, query, fragment, or invalid port")
    return _req(parsed.scheme == "https" or (parsed.scheme == "http" and allow_insecure_localhost and parsed.hostname.lower() in _LOCALHOST_HOSTS), "webhook URL must use https:// (or http://localhost with --allow-insecure-localhost)", cleaned)
def validate_app_name(raw: str) -> str:
    cleaned = raw.strip() if isinstance(raw, str) else ""
    _req(1 <= len(cleaned) <= _MAX_APP_NAME_LEN, f"app name must be 1..{_MAX_APP_NAME_LEN} characters")
    return _req(not any(ord(c) < 32 or ord(c) == 127 or c in worker._UNICODE_LINE_SEPS for c in cleaned), "app name contains forbidden control characters", cleaned)
def validate_org(raw: str | None) -> str | None: return None if raw is None else _req(isinstance(raw, str) and raw == raw.strip() and bool(_ORG_RE.fullmatch(raw)), f"invalid --org {raw!r}; expected a GitHub organization login", raw)  # noqa: E704
def validate_port(raw: int) -> int: return _req(type(raw) is int and 0 <= raw <= 65535, f"invalid --port {raw!r}; expected integer 0..65535", raw)  # noqa: E704
def validate_conversion_code(raw: str) -> str: return _req(isinstance(raw, str) and raw not in {".", ".."} and bool(_CODE_RE.fullmatch(raw)), "invalid GitHub App manifest conversion code", raw)  # noqa: E704
def default_app_name() -> str: return f"{DEFAULT_APP_NAME_PREFIX}-{secrets.token_hex(4)}"  # noqa: E704
def _validate_app_id(raw: Any) -> str: return _req(isinstance(raw, str) and 1 <= len(raw) <= 20 and raw.isascii() and raw.isdigit() and int(raw) > 0, "invalid app id", raw)  # noqa: E704
def _validate_app_slug(raw: Any) -> str:
    _req(isinstance(raw, str) and bool(raw) and not any(c.isspace() for c in raw), "GitHub App slug is missing or invalid")
    lowered = raw.lower()
    _req(bool(github_app_auth._APP_SLUG_RE.fullmatch(lowered)) and not lowered.endswith("[bot]"), "GitHub App slug does not match Cloud Gate format (1..39 chars [a-z0-9-])")
    return lowered
def _format_perms(perms: Mapping[str, str]) -> str: return ",".join(f"{k}:{v}" for k, v in sorted(perms.items()))  # noqa: E704
def _validate_perms_map(raw: Any, *, label: str = "GitHub App permissions") -> dict[str, str]:
    _req(isinstance(raw, Mapping) and bool(raw) and all(isinstance(k, str) and isinstance(v, str) and k in _ALLOWED_PERM_KEYS and v in _ALLOWED_PERM_LEVELS for k, v in raw.items()), f"invalid {label}")
    return {str(k): str(v) for k, v in raw.items()}
def _parse_perms(raw: Any) -> dict[str, str]:
    items = _req(isinstance(raw, str) and bool(raw), "invalid saved GitHub App permissions", raw).split(",")
    parts = [it.split(":", 1) for it in items if ":" in it]
    _req(len(parts) == len(items) and len({k for k, _ in parts}) == len(parts), "invalid saved GitHub App permissions")
    return _validate_perms_map(dict(parts), label="saved GitHub App permissions")
def build_manifest(*, name: str, webhook_url: str, redirect_url: str, profile: str = DEFAULT_PROFILE, allow_checks_write: bool = False, allow_actions_read: bool = False, allow_contents_read: bool = False, allow_auto_merge: bool = False) -> dict[str, Any]:
    try: prof = github_app_profiles.get_profile(profile)  # noqa: E701
    except github_app_profiles.PermissionProfileError as exc: raise AppCreateError(str(exc)) from exc  # noqa: E701
    if allow_checks_write: _req("checks" in prof.optional_permissions, f"--allow-checks-write is not allowed with profile {prof.name!r} (use --profile active or active_pr_ops)")  # noqa: E701
    if allow_auto_merge: _req(prof.allows_pr_ops, f"--allow-auto-merge requires --profile active_pr_ops (got {prof.name!r})")  # noqa: E701
    try: perms = prof.token_request_permissions(allow_checks_write=allow_checks_write, allow_actions_read=allow_actions_read, allow_contents_read=allow_contents_read)  # noqa: E701
    except github_app_profiles.PermissionProfileError as exc: raise AppCreateError(str(exc)) from exc  # noqa: E701
    if allow_auto_merge: perms["contents"] = "write"  # noqa: E701
    events = [*MANIFEST_BASE_EVENTS, *(["push"] if (allow_contents_read or allow_auto_merge) else []), *(["workflow_run"] if allow_actions_read else [])]
    return {"name": validate_app_name(name), "url": DEFAULT_HOMEPAGE_URL, "hook_attributes": {"url": webhook_url, "active": True}, "redirect_url": redirect_url, "public": False, "default_permissions": perms, "default_events": events}
def build_manifest_action_url(*, org: str | None = None, state: str | None = None) -> str:
    valid_org = validate_org(org)
    base = f"{GITHUB_WEB_BASE}/organizations/{valid_org}/settings/apps/new" if valid_org else f"{GITHUB_WEB_BASE}/settings/apps/new"
    return f"{base}?{urlparse.urlencode({'state': state})}" if state else base
def render_manifest_form_html(*, action_url: str, manifest: Mapping[str, Any], nonce: str) -> bytes:
    manifest_json = json.dumps(dict(manifest), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><title>Code Mower GitHub App Setup</title></head><body><p>Redirecting to GitHub to create your Code Mower GitHub App...</p><form id=\"manifest-form\" method=\"post\" action=\"{html.escape(action_url, quote=True)}\"><input type=\"hidden\" name=\"manifest\" value=\"{html.escape(manifest_json, quote=True)}\"><button type=\"submit\">Continue to GitHub</button></form><script nonce=\"{html.escape(nonce, quote=True)}\">document.getElementById(\"manifest-form\").submit();</script></body></html>").encode("utf-8")
def validate_callback_query(query: str, *, expected_state: str) -> str:
    params = urlparse.parse_qs(query, keep_blank_values=False, strict_parsing=False)
    states, codes = params.get("state") or [], params.get("code") or []
    _req(len(states) == 1 and states[0].isascii() and secrets.compare_digest(states[0], expected_state), "CSRF state validation failed on GitHub App callback")
    _req(len(codes) == 1, "missing or duplicate code parameter on GitHub App callback")
    return validate_conversion_code(codes[0])
def _default_http_req(method: str, url: str, headers: Mapping[str, str], timeout: float) -> tuple[int | None, bytes, str | None]:
    req = urlrequest.Request(url, data=(b"" if method == "POST" else None), method=method, headers=dict(headers))
    try:
        with urlrequest.build_opener(worker._NoRedirectHandler()).open(req, timeout=timeout) as resp:
            status, raw = int(getattr(resp, "status", 200)), resp.read(worker.MAX_RESPONSE_BYTES + 1)
    except urlerror.HTTPError as exc:
        code = int(exc.code)
        with suppress(Exception): exc.close()  # noqa: E701
        return code, b"", None
    except worker.WorkerControlPlaneError as exc: return exc.status_code, b"", str(exc)  # noqa: E701
    except (urlerror.URLError, http.client.HTTPException, OSError, TimeoutError) as exc: return None, b"", type(exc).__name__  # noqa: E701
    return (status, b"", f"response exceeded {worker.MAX_RESPONSE_BYTES} bytes") if len(raw) > worker.MAX_RESPONSE_BYTES else (status, raw, None)
def _gh_api_json(method: str, url: str, *, extra_headers: Mapping[str, str] | None = None, http_fn: HttpPostFn | None = None, timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS, ok_statuses: frozenset[int] = frozenset({200}), label: str = "GitHub API") -> dict[str, Any]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": f"code-mower/{__version__}", **(extra_headers or {})}
    status, raw, err = (_default_http_req(method, url, headers, timeout) if http_fn is None else http_fn(url, headers, timeout))
    _req(err is None, f"{label} request failed ({err})")
    _req(status in ok_statuses, f"{label} failed with HTTP {status}")
    try: payload = json.loads(raw.decode("utf-8")) if raw.strip() else None  # noqa: E701
    except (UnicodeDecodeError, ValueError) as exc: raise AppCreateError(f"{label} returned invalid JSON") from exc  # noqa: E701
    if not isinstance(payload, dict): raise AppCreateError(f"{label} returned non-object JSON")  # noqa: E701
    return payload
def _verify_rs256_prereq(env: Mapping[str, str]) -> None:
    try:
        from cryptography.hazmat.primitives import hashes, serialization  # noqa: F401
        from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: F401
    except ModuleNotFoundError:
        _req(os.name == "posix" and bool(shutil.which("openssl", path=env.get("PATH"))), "RS256 key validation requires cryptography (install code-mower[github-app]) or openssl on PATH")
def _normalize_pem(raw: Any) -> str:
    _req(isinstance(raw, str), "GitHub App conversion response missing valid PEM private key")
    text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    _req(text and len(text.encode("utf-8")) <= _MAX_PEM_BYTES, "GitHub App conversion response PEM private key is empty or oversized")
    _req(not any((ord(c) < 32 and c != "\n") or ord(c) >= 127 or c in {'"', "\\"} for c in text), "GitHub App conversion response PEM private key contains unsupported characters")
    lines = text.splitlines()
    hm, fm = (_PEM_HEADER_RE.fullmatch(lines[0]) if lines else None), (_PEM_FOOTER_RE.fullmatch(lines[-1]) if lines else None)
    _req(len(lines) >= 3 and hm is not None and fm is not None and hm.group(1) == fm.group(1), "GitHub App conversion response PEM private key has invalid PEM framing")
    try: der = base64.b64decode("".join(lines[1:-1]), validate=True)  # noqa: E701
    except ValueError as exc: raise AppCreateError("GitHub App PEM private key has invalid base64 body") from exc  # noqa: E701
    _req(hm.group(1) == "RSA PRIVATE KEY" or b"\x06\x09\x2a\x86\x48\x86\xf7\x0d\x01\x01\x01" in der[:32], "GitHub App PEM private key must be an RSA private key")
    normalized = "\n".join(lines) + "\n"
    try: github_app_auth.sign_rs256(b"code-mower-key-check", normalized)  # noqa: E701
    except github_app_auth.GitHubAppAuthError as exc: raise AppCreateError("GitHub App PEM private key is not a valid RSA private key") from exc  # noqa: E701
    return normalized
def exchange_manifest_code(code: str, *, http_post: HttpPostFn | None = None, timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS) -> tuple[dict[str, str], dict[str, Any]]:
    payload = _gh_api_json("POST", f"{GITHUB_API_BASE}/app-manifests/{validate_conversion_code(code)}/conversions", http_fn=http_post, timeout=timeout, ok_statuses=frozenset({200, 201}), label="GitHub App manifest conversion")
    raw_id = payload.get("id")
    _req(type(raw_id) is int and raw_id > 0, "GitHub App manifest conversion response missing positive integer id")
    app_slug, granted_perms = _validate_app_slug(payload.get("slug")), _validate_perms_map(payload.get("permissions"), label="GitHub App conversion response permissions")
    pem, raw_secret = _normalize_pem(payload.get("pem")), payload.get("webhook_secret")
    _req(isinstance(raw_secret, str) and len(raw_secret.encode("utf-8")) <= _MAX_SECRET_BYTES, "GitHub App manifest conversion response missing valid webhook_secret")
    try: webhook_secret = worker._validate_secret_token(raw_secret, ENV_WEBHOOK_SECRET)  # noqa: E701
    except worker.WorkerError as exc: raise AppCreateError(str(exc)) from None  # noqa: E701
    return {ENV_APP_ID: str(raw_id), ENV_APP_SLUG: app_slug, ENV_PRIVATE_KEY: pem, ENV_WEBHOOK_SECRET: webhook_secret}, {"app_id": raw_id, "slug": app_slug, "permissions": granted_perms, **{k: (payload.get(k) if isinstance(payload.get(k), str) else None) for k in ("name", "html_url")}}
def fetch_live_app_permissions(creds: Mapping[str, str], *, http_get: HttpPostFn | None = None, timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS) -> dict[str, str]:
    try: app_jwt = github_app_auth.mint_app_jwt(creds[ENV_APP_ID], creds[ENV_PRIVATE_KEY])  # noqa: E701
    except github_app_auth.GitHubAppAuthError as exc: raise AppCreateError(f"failed to authenticate saved GitHub App credentials: {exc}") from None  # noqa: E701
    payload = _gh_api_json("GET", f"{GITHUB_API_BASE}/app", extra_headers={"Authorization": f"Bearer {app_jwt}"}, http_fn=http_get, timeout=timeout, label="GitHub App live metadata")
    _req(payload.get("id") == int(creds[ENV_APP_ID]) and _validate_app_slug(payload.get("slug")) == creds[ENV_APP_SLUG], "saved GitHub App credentials do not match live GitHub App id/slug")
    return _validate_perms_map(payload.get("permissions"), label="live GitHub App permissions")
def format_cloud_gate_env(creds: Mapping[str, str], *, allow_insecure_localhost: bool = True) -> bytes:
    app_id, app_slug, perms_str = _validate_app_id(creds.get(ENV_APP_ID)), _validate_app_slug(creds.get(ENV_APP_SLUG)), _format_perms(_parse_perms(creds.get(ENV_MANIFEST_PERMISSIONS)))
    webhook_url, pem_escaped = validate_webhook_url(creds.get(ENV_WEBHOOK_URL, ""), allow_insecure_localhost=allow_insecure_localhost), _normalize_pem(creds[ENV_PRIVATE_KEY]).rstrip("\n").replace("\n", "\\n")
    try: secret_line = worker_service._format_env_line(ENV_WEBHOOK_SECRET, worker._validate_secret_token(creds[ENV_WEBHOOK_SECRET], ENV_WEBHOOK_SECRET))  # noqa: E701
    except (worker.WorkerError, worker_service.WorkerServiceError) as exc: raise AppCreateError(str(exc)) from None  # noqa: E701
    return f'{ENV_APP_ID}={app_id}\n{ENV_APP_SLUG}={app_slug}\n{ENV_WEBHOOK_URL}={webhook_url}\n{ENV_MANIFEST_PERMISSIONS}={perms_str}\n{ENV_PRIVATE_KEY}="{pem_escaped}"\n{secret_line}\n'.encode("utf-8")
def _assert_posix_secret_fs() -> None: _req(os.name == "posix", "code-mower app create requires a POSIX host to enforce 0600 secret file permissions")  # noqa: E704
def _validate_ancestors(parent: Path, *, home: Path | None, create: bool) -> None:
    abs_p, abs_h = Path(os.path.abspath(str(parent))), (Path(os.path.abspath(str(home))) if home is not None else None)
    cur = Path(abs_p.anchor)
    for part in abs_p.parts[1:]:
        cur, created = cur / part, False
        try: st = os.lstat(cur)  # noqa: E701
        except FileNotFoundError:
            if not create: raise AppCreateError(f"saved Cloud Gate env directory not found: {cur}") from None  # noqa: E701
            try: os.mkdir(cur, 0o700); created = True  # noqa: E701, E702
            except FileExistsError: pass  # noqa: E701
            except OSError as exc: raise AppCreateError(f"cannot create cloud-gate env directory {cur}: {exc}") from exc  # noqa: E701
            st = os.lstat(cur)
        except OSError as exc: raise AppCreateError(f"cannot inspect cloud-gate env directory {cur}: {exc}") from exc  # noqa: E701
        if stat.S_ISLNK(st.st_mode):
            if sys.platform == "darwin" and cur != abs_p and cur in _DARWIN_ROOT_SYMLINKS and st.st_uid == 0: continue  # noqa: E701
            raise AppCreateError(f"refusing symlinked cloud-gate env directory: {cur}")
        _req(stat.S_ISDIR(st.st_mode), f"cloud-gate env directory is not a directory: {cur}")
        if created or (abs_h is not None and cur.is_relative_to(abs_h) and cur != abs_h): worker_service._assert_safe_dir(cur, "cloud-gate env directory")  # noqa: E701
def load_cloud_gate_env(path: Path, *, home: Path | None = None, allow_insecure_localhost: bool = False) -> dict[str, str]:
    _assert_posix_secret_fs()
    dir_fd = -1
    try:
        _validate_ancestors(path.parent, home=home, create=False)
        dir_fd = runners._open_safe_dir(path.parent, "cloud-gate env directory")
        text = runners._decode_env_text(runners._read_regular_env_bytes(path, "cloud-gate env file", mode_policy="0600", dir_fd=dir_fd)[0], "cloud-gate env file")
    except (OSError, runners.RunnerError, worker_service.WorkerServiceError) as exc: raise AppCreateError(str(exc)) from exc  # noqa: E701
    finally:
        with suppress(OSError): (os.close(dir_fd) if dir_fd >= 0 else None)  # noqa: E701
    parsed: dict[str, str] = {}
    for lineno, line in enumerate(text.split("\n"), start=1):
        _req(not any(c in worker._UNICODE_LINE_SEPS for c in line), f"cloud-gate env:{lineno}: forbidden line separator")
        if not (s := line.strip()) or s.startswith("#"): continue  # noqa: E701
        key, raw_val = _req("=" in line, f"cloud-gate env:{lineno}: missing '='", line).split("=", 1)
        _req(key in SAVED_ENV_KEYS and key not in parsed and not any(ord(c) < 32 or ord(c) == 127 for c in raw_val), f"cloud-gate env:{lineno}: unsupported, duplicate, or invalid entry")
        if key == ENV_PRIVATE_KEY:
            _req(len(raw_val) >= 2 and raw_val[0] == '"' and raw_val[-1] == '"' and '"' not in raw_val[1:-1] and "\\" not in raw_val[1:-1].replace("\\n", ""), f"cloud-gate env:{lineno}: malformed {ENV_PRIVATE_KEY}")
            parsed[key] = _normalize_pem(raw_val[1:-1].replace("\\n", "\n"))
        elif key == ENV_WEBHOOK_SECRET:
            try: parsed[key] = worker._validate_secret_token(runners._parse_strict_shared_env(f"{key}={raw_val}\n".encode(), f"cloud-gate env:{lineno}")[key], ENV_WEBHOOK_SECRET)  # noqa: E701
            except (runners.RunnerError, worker.WorkerError) as exc: raise AppCreateError(str(exc)) from None  # noqa: E701
        elif key == ENV_WEBHOOK_URL: parsed[key] = validate_webhook_url(raw_val, allow_insecure_localhost=allow_insecure_localhost)  # noqa: E701
        elif key == ENV_MANIFEST_PERMISSIONS: parsed[key] = _format_perms(_parse_perms(raw_val))  # noqa: E701
        elif key == ENV_APP_SLUG: parsed[key] = _validate_app_slug(raw_val)  # noqa: E701
        elif key == ENV_APP_ID: parsed[key] = _validate_app_id(raw_val)  # noqa: E701
    _req(set(parsed) == set(SAVED_ENV_KEYS), f"cloud-gate env {path} is missing required keys ({', '.join(SAVED_ENV_KEYS)})")
    return parsed
def _resolve_output_path(output: str | Path | None, *, home: Path) -> Path:
    if output is None: return Path(os.path.abspath(str(home / DEFAULT_OUTPUT_REL)))  # noqa: E701
    raw = str(output).strip()
    _req(bool(raw) and ".." not in Path(raw).parts, f"refusing empty or '..' path traversal in --output: {output}")
    try: return Path(os.path.abspath(str(runners._expand_path(raw, home=home))))  # noqa: E701
    except runners.RunnerError as exc: raise AppCreateError(str(exc)) from exc  # noqa: E701
def _preflight_output_dir(path: Path, *, home: Path) -> None:
    _assert_posix_secret_fs()
    try:
        _validate_ancestors(path.parent, home=home, create=True)
        dir_fd = runners._open_safe_dir(path.parent, "cloud-gate env directory")
        with suppress(OSError): os.close(dir_fd)  # noqa: E701
        _req(os.access(path.parent, os.W_OK), f"cloud-gate env directory is not writable: {path.parent}")
    except (OSError, worker_service.WorkerServiceError, runners.RunnerError) as exc: raise AppCreateError(str(exc)) from exc  # noqa: E701
def write_cloud_gate_env_atomic(path: Path, creds: Mapping[str, str], *, home: Path, expected_sig: tuple[int, int, int, int, int] | None) -> None:
    _preflight_output_dir(path, home=home)
    try: runners._atomic_write_secret_env(path, format_cloud_gate_env(creds), expected_sig=expected_sig)  # noqa: E701
    except runners.RunnerError as exc: raise AppCreateError(str(exc)) from exc  # noqa: E701
def _railway_set_command(key: str, *, service: str, environment: str, skip_deploys: bool = False) -> list[str]:
    return ["railway", "variable", "set", key, "--stdin", *(["--skip-deploys"] if skip_deploys else []), "--service", service, "--environment", environment]
def sync_railway_credentials(creds: Mapping[str, str], *, service: str, environment: str, run: RunFn, env: Mapping[str, str], timeout: float = 30.0) -> dict[str, Any]:
    synced_keys, commands, base = [], [], {"enabled": True, "service": service, "environment": environment}
    for idx, key in enumerate(CREDENTIAL_ENV_KEYS):
        commands.append(cmd := _railway_set_command(key, service=service, environment=environment, skip_deploys=(idx < len(CREDENTIAL_ENV_KEYS) - 1)))
        try: proc = run(cmd, shell=False, capture_output=True, text=True, check=False, timeout=timeout, input=creds[key], env=dict(env))  # noqa: E701
        except (OSError, subprocess.SubprocessError) as exc: return {**base, "applied": False, "ok": False, "synced_keys": synced_keys, "failed_key": key, "commands": commands, "error": f"railway CLI failed for {key} ({type(exc).__name__})"}  # noqa: E701
        if proc.returncode != 0: return {**base, "applied": False, "ok": False, "synced_keys": synced_keys, "failed_key": key, "exit_code": proc.returncode, "commands": commands, "error": f"railway variable set failed for {key} (exit {proc.returncode})"}  # noqa: E701
        synced_keys.append(key)
    return {**base, "applied": True, "ok": True, "synced_keys": synced_keys, "commands": commands}
def _await_manifest_callback(*, port: int, name: str, webhook_url: str, org: str | None, state: str, profile: str, allow_checks_write: bool, allow_actions_read: bool, allow_contents_read: bool, allow_auto_merge: bool, no_browser: bool, timeout: float, open_browser: BrowserFn | None, on_ready: ReadyFn | None) -> tuple[str, dict[str, Any], int]:
    done, lock, result, holder = threading.Event(), threading.Lock(), {}, {"launch_used": False}
    nonce, launch_token, action_url = secrets.token_urlsafe(16), secrets.token_urlsafe(24), build_manifest_action_url(org=org, state=state)

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None: return  # noqa: A002, E704
        def _send(self, code: int, body: bytes, ctype: str, extra: Mapping[str, str] | None = None) -> None:
            self.send_response(code)
            for k, v in (("Content-Type", ctype), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"), *(extra or {}).items()): self.send_header(k, v)  # noqa: E701
            self.end_headers(); self.wfile.write(body)  # noqa: E702
        def do_GET(self) -> None:  # noqa: N802
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            if host_hdr and host_hdr not in {f"127.0.0.1:{holder['port']}", f"localhost:{holder['port']}"}: return self._send(403, b"Forbidden host.\n", "text/plain; charset=utf-8")  # noqa: E701
            parsed = urlparse.urlsplit(self.path)
            if parsed.path == "/start":
                toks = urlparse.parse_qs(parsed.query, keep_blank_values=False).get("token") or []
                with lock:
                    ok_tok = len(toks) == 1 and toks[0].isascii() and secrets.compare_digest(toks[0], launch_token) and not holder["launch_used"]
                    if ok_tok: holder["launch_used"] = True  # noqa: E701
                if not ok_tok: return self._send(403, b"Invalid or expired setup token.\n", "text/plain; charset=utf-8")  # noqa: E701
                return self._send(200, holder["form_html"], "text/html; charset=utf-8", {"Content-Security-Policy": f"default-src 'none'; form-action {GITHUB_WEB_BASE}; script-src 'nonce-{nonce}'"})
            if parsed.path != "/callback": return self._send(404, b"Not found.\n", "text/plain; charset=utf-8")  # noqa: E701
            try: code = validate_callback_query(parsed.query, expected_state=state)  # noqa: E701
            except AppCreateError: return self._send(400, b"Invalid callback state or code.\n", "text/plain; charset=utf-8")  # noqa: E701
            accepted = False
            with lock:
                if "code" not in result: result["code"], accepted = code, True  # noqa: E701
            try: self._send(200, b"<!DOCTYPE html><html><body><p>Code Mower GitHub App authorized. You may close this tab.</p></body></html>", "text/html; charset=utf-8")  # noqa: E701
            except OSError: pass  # noqa: E701
            finally:
                if accepted: done.set()  # noqa: E701
    class _CallbackHTTPServer(ThreadingHTTPServer): daemon_threads = True  # noqa: E701
    try: server = _CallbackHTTPServer(("127.0.0.1", port), _Handler)  # noqa: E701
    except OSError as exc: raise AppCreateError(f"failed to bind local callback server on 127.0.0.1:{port}: {exc}") from exc  # noqa: E701
    bound_port = int(server.server_address[1])
    manifest = build_manifest(name=name, webhook_url=webhook_url, redirect_url=f"http://127.0.0.1:{bound_port}/callback", profile=profile, allow_checks_write=allow_checks_write, allow_actions_read=allow_actions_read, allow_contents_read=allow_contents_read, allow_auto_merge=allow_auto_merge)
    holder.update({"port": bound_port, "form_html": render_manifest_form_html(action_url=action_url, manifest=manifest, nonce=nonce)})
    start_url = f"http://127.0.0.1:{bound_port}/start?{urlparse.urlencode({'token': launch_token})}"
    (thread := threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)).start()
    try:
        deadline, opened_box = time.monotonic() + timeout, [False]
        if not no_browser:
            opener = webbrowser.open if open_browser is None else open_browser
            def _launch() -> None:
                with suppress(Exception): opened_box[0] = bool(opener(start_url))  # noqa: E701
            (bt := threading.Thread(target=_launch, daemon=True)).start(); bt.join(timeout=min(2.0, max(0.0, deadline - time.monotonic())))  # noqa: E702
        if on_ready is not None and (no_browser or not opened_box[0]): on_ready(start_url)  # noqa: E701
        _req(done.wait(timeout=max(0.0, deadline - time.monotonic())), f"timed out waiting for GitHub App manifest callback after {timeout:g}s")
        return result["code"], manifest, bound_port
    finally:
        server.shutdown(); thread.join(timeout=2.0); server.server_close()  # noqa: E702
def _railway_list_vars(*, service: str, environment: str, run: RunFn, env: Mapping[str, str], timeout: float = 15.0) -> tuple[bool, dict[str, str | None], str | None]:
    cmd = ["railway", "variable", "list", "--service", service, "--environment", environment, "--json"]
    try: proc = run(cmd, shell=False, capture_output=True, text=True, check=False, timeout=timeout, stdin=subprocess.DEVNULL, env=dict(env))  # noqa: E701
    except (OSError, subprocess.SubprocessError) as exc: return False, {}, f"railway variable list failed ({type(exc).__name__})"  # noqa: E701
    if proc.returncode != 0: return False, {}, f"railway variable list failed for service {service!r} in environment {environment!r} (exit {proc.returncode})"  # noqa: E701
    try: parsed = json.loads(proc.stdout or "")  # noqa: E701
    except ValueError: return False, {}, f"railway variable list returned invalid JSON for service {service!r}"  # noqa: E701
    if not isinstance(parsed, Mapping) or not all(isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in parsed.items()): return False, {}, f"railway variable list returned unexpected JSON schema for service {service!r}"  # noqa: E701
    return True, dict(parsed), None
def _rw_truthy(rw_vars: Mapping[str, str | None], key: str) -> bool: return isinstance(v := rw_vars.get(key), str) and v.strip().lower() in {"1", "true", "yes", "on"}  # noqa: E704
def _railway_required_permissions(rw_vars: Mapping[str, str | None]) -> tuple[dict[str, str], str]:
    if sealed := [k for k in _RAILWAY_PERM_KEYS if k in rw_vars and rw_vars[k] is None]: raise github_app_profiles.PermissionProfileError(f"cannot verify sealed/null Railway permission setting(s): {', '.join(sealed)}")  # noqa: E701
    raw_prof = (rw_vars["CODE_MOWER_GITHUB_APP_PROFILE"] or "").strip().lower() if "CODE_MOWER_GITHUB_APP_PROFILE" in rw_vars else DEFAULT_PROFILE
    if raw_prof not in PROFILE_CHOICES: raise github_app_profiles.PermissionProfileError(f"invalid CODE_MOWER_GITHUB_APP_PROFILE; expected one of: {', '.join(PROFILE_CHOICES)}")  # noqa: E701
    prof = github_app_profiles.get_profile(raw_prof)
    cw, ar = _rw_truthy(rw_vars, "CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE"), _rw_truthy(rw_vars, "CODE_MOWER_GITHUB_APP_ACTIONS_READ")
    cr = (prof.allows_pr_ops and _rw_truthy(rw_vars, "CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ")) or _rw_truthy(rw_vars, "CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS")
    req = prof.token_request_permissions(allow_checks_write=cw, allow_actions_read=ar, allow_contents_read=cr)
    if _rw_truthy(rw_vars, "CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE"):
        if not prof.allows_pr_ops: raise github_app_profiles.PermissionProfileError("CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE requires active_pr_ops")  # noqa: E701
        req["contents"] = "write"
    flags = [f"--profile {prof.name}", *(["--allow-checks-write"] if (cw and "checks" in prof.optional_permissions) else []), *(["--allow-actions-read"] if ar else []), *(["--allow-contents-read"] if req.get("contents") == "read" else []), *(["--allow-auto-merge"] if req.get("contents") == "write" else [])]
    return req, " ".join(flags)
def _verify_railway_target(webhook_url: str, *, manifest_perms: Mapping[str, str], service: str, environment: str, run: RunFn, env: Mapping[str, str]) -> tuple[bool, str | None, str | None]:
    if (pw := urlparse.urlsplit(webhook_url)).scheme != "https" or pw.port not in (None, 443): return False, None, "refusing --sync-railway: Railway public domains require https:// on default port 443"  # noqa: E701
    dom_ok, dom_detail = worker_service._verify_railway_service_matches_url(webhook_url, service=service, environment=environment, run=run, env=env)
    if not dom_ok: return False, None, f"refusing --sync-railway: {dom_detail}"  # noqa: E701
    vars_ok, rw_vars, vars_err = _railway_list_vars(service=service, environment=environment, run=run, env=env)
    if not vars_ok: return False, None, f"refusing --sync-railway: {vars_err}"  # noqa: E701
    if conflicts := [k for k in _RAILWAY_CONFLICT_KEYS if k in rw_vars]: return False, None, f"refusing --sync-railway: Railway defines conflicting/stale {', '.join(conflicts)}; remove before syncing new App credentials"  # noqa: E701
    try: req_perms, flag_hint = _railway_required_permissions(rw_vars)  # noqa: E701
    except github_app_profiles.PermissionProfileError as exc: return False, None, f"refusing --sync-railway: Railway service has invalid Cloud Gate permission settings ({exc})"  # noqa: E701
    if missing := [f"{k}:{v}" for k, v in sorted(req_perms.items()) if github_app_profiles._LEVEL_RANK.get(manifest_perms.get(k, "none"), 0) < github_app_profiles._LEVEL_RANK.get(v, 0)]:
        return False, None, f"refusing --sync-railway: Railway requires permissions {', '.join(missing)} not granted by this App manifest (re-run with {flag_hint})"
    return True, dom_detail, None
def _retry_railway_cmd(*, webhook_url: str, output: Path, service: str, environment: str, allow_insecure_localhost: bool) -> str:
    return shlex.join(["code-mower", "app", "create", "--retry-railway", "--webhook-url", webhook_url, *(["--allow-insecure-localhost"] if allow_insecure_localhost else []), "--output", str(output), "--sync-railway", "--railway-service", service, "--railway-env", environment, "--apply"])
def run_app_create(*, webhook_url: str | None = None, allow_insecure_localhost: bool = False, profile: str = DEFAULT_PROFILE, allow_checks_write: bool = False, allow_actions_read: bool = False, allow_contents_read: bool = False, allow_auto_merge: bool = False, name: str | None = None, org: str | None = None, output: str | Path | None = None, force: bool = False, sync_railway: bool = False, confirm_railway_overwrite: bool = False, retry_railway: bool = False, railway_service: str | None = None, railway_env: str | None = None, port: int = 0, timeout: float = DEFAULT_CALLBACK_TIMEOUT_SECONDS, no_browser: bool = False, apply: bool = False, http_post: HttpPostFn | None = None, http_get: HttpPostFn | None = None, run: RunFn | None = None, open_browser: BrowserFn | None = None, on_ready: ReadyFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> dict[str, Any]:
    eff_env, runner = (os.environ if env is None else env), (subprocess.run if run is None else run)
    try: base_home, valid_r_svc, valid_r_env, valid_timeout = worker_service._home(home, env), worker_service._validate_railway_name(railway_service, flag="--railway-service"), worker_service._validate_railway_name(railway_env, flag="--railway-env"), worker._pos_float(timeout, "timeout")  # noqa: E701
    except (worker_service.WorkerServiceError, worker.WorkerError) as exc: raise AppCreateError(str(exc)) from exc  # noqa: E701
    valid_name, valid_org, valid_port = validate_app_name(default_app_name() if name is None else name), validate_org(org), validate_port(port)
    _req(not retry_railway or sync_railway, "--retry-railway requires --sync-railway")
    _req(not confirm_railway_overwrite or sync_railway, "--confirm-railway-overwrite requires --sync-railway")
    _req(not sync_railway or (valid_r_svc is not None and valid_r_env is not None), "--sync-railway requires explicit --railway-service and --railway-env")
    valid_webhook = validate_webhook_url(webhook_url, allow_insecure_localhost=allow_insecure_localhost) if webhook_url is not None else _req(not apply or retry_railway, "--webhook-url is required with --apply", "https://example.invalid/webhook")
    if sync_railway and webhook_url is not None: _req((pw := urlparse.urlsplit(valid_webhook)).scheme == "https" and pw.port in (None, 443), "refusing --sync-railway: Railway public domains require https:// on default port 443")  # noqa: E701
    target_output = _resolve_output_path(output, home=base_home)
    initial_st = os.lstat(target_output) if os.path.lexists(target_output) else None
    _req(initial_st is None or (not stat.S_ISLNK(initial_st.st_mode) and stat.S_ISREG(initial_st.st_mode)), f"refusing symlinked or non-regular output file: {target_output}")
    manifest = None if retry_railway else build_manifest(name=valid_name, webhook_url=valid_webhook, redirect_url=f"http://127.0.0.1:{valid_port}/callback", profile=profile, allow_checks_write=allow_checks_write, allow_actions_read=allow_actions_read, allow_contents_read=allow_contents_read, allow_auto_merge=allow_auto_merge)
    action_url_preview, last_idx = (None if retry_railway else build_manifest_action_url(org=valid_org)), len(CREDENTIAL_ENV_KEYS) - 1
    rw_commands = [_railway_set_command(k, service=valid_r_svc, environment=valid_r_env, skip_deploys=(i < last_idx)) for i, k in enumerate(CREDENTIAL_ENV_KEYS)] if (sync_railway and valid_r_svc and valid_r_env) else []
    report: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "action": "app.create", "ok": True, "dry_run": not apply, "profile": None if retry_railway else profile, "org": None if retry_railway else valid_org, "github_action_url": action_url_preview, "manifest": manifest, "output_path": str(target_output), "credential_keys": list(CREDENTIAL_ENV_KEYS), "railway_sync": {"enabled": sync_railway, "applied": False, "service": valid_r_svc, "environment": valid_r_env, "commands": rw_commands}, "env_written": False, "reused_env": False}
    if not apply:
        rw_note = "" if confirm_railway_overwrite else " (--confirm-railway-overwrite required with --apply)"
        if retry_railway:
            saved = load_cloud_gate_env(target_output, home=base_home, allow_insecure_localhost=allow_insecure_localhost)
            if webhook_url is not None: _req(valid_webhook == saved[ENV_WEBHOOK_URL], f"refusing --retry-railway: --webhook-url does not match saved {ENV_WEBHOOK_URL} in {target_output}")  # noqa: E701
            report["planned_actions"] = [f"Load saved 0600 credentials from {target_output}", f"Verify Railway domain ({saved[ENV_WEBHOOK_URL]}) and sync {', '.join(CREDENTIAL_ENV_KEYS)} via Railway CLI stdin to {valid_r_svc} ({valid_r_env}){rw_note}"]
        else:
            report["planned_actions"] = [f"Bind local 127.0.0.1:{valid_port} callback server with one-time launch token and CSRF state", f"POST GitHub App manifest to {action_url_preview}", f"Exchange callback code via POST {GITHUB_API_BASE}/app-manifests/{{code}}/conversions", f"Atomically write 0600 env file at {target_output} ({', '.join(SAVED_ENV_KEYS)})", *([f"Verify Railway domain and sync {', '.join(CREDENTIAL_ENV_KEYS)} via Railway CLI stdin to {valid_r_svc} ({valid_r_env}){rw_note}"] if sync_railway else [])]
        return report
    _assert_posix_secret_fs()
    _verify_rs256_prereq(eff_env)
    _req(not sync_railway or confirm_railway_overwrite, "refusing --sync-railway without --confirm-railway-overwrite: sealed Railway variables may be omitted from `railway variable list`; verify the target service/environment and pass --confirm-railway-overwrite to write App credentials")
    if retry_railway:
        creds = load_cloud_gate_env(target_output, home=base_home, allow_insecure_localhost=allow_insecure_localhost)
        if webhook_url is not None: _req(valid_webhook == creds[ENV_WEBHOOK_URL], f"refusing --retry-railway: --webhook-url does not match saved {ENV_WEBHOOK_URL} in {target_output}")  # noqa: E701
        valid_webhook, manifest_perms = creds[ENV_WEBHOOK_URL], fetch_live_app_permissions(creds, http_get=http_get)
        report.update({"reused_env": True, "app": {"app_id": int(creds[ENV_APP_ID]), "slug": creds[ENV_APP_SLUG], "permissions": manifest_perms, "name": None, "html_url": None}})
    else:
        assert manifest is not None
        manifest_perms = manifest["default_permissions"]
        _req(initial_st is None or force, f"output file already exists: {target_output} (pass --force to overwrite or choose a distinct --output path)")
        _preflight_output_dir(target_output, home=base_home)
        if sync_railway:
            assert valid_r_svc is not None and valid_r_env is not None
            ok_pre, _, err_pre = _verify_railway_target(valid_webhook, manifest_perms=manifest_perms, service=valid_r_svc, environment=valid_r_env, run=runner, env=eff_env)
            _req(ok_pre, err_pre or "refusing --sync-railway")
        code, live_manifest, bound_port = _await_manifest_callback(port=valid_port, name=valid_name, webhook_url=valid_webhook, org=valid_org, state=secrets.token_urlsafe(32), profile=profile, allow_checks_write=allow_checks_write, allow_actions_read=allow_actions_read, allow_contents_read=allow_contents_read, allow_auto_merge=allow_auto_merge, no_browser=no_browser, timeout=valid_timeout, open_browser=open_browser, on_ready=on_ready)
        try: creds, meta = exchange_manifest_code(code, http_post=http_post)  # noqa: E701
        except AppCreateError as exc:
            apps_url = f"{GITHUB_WEB_BASE}/organizations/{valid_org}/settings/apps" if valid_org else f"{GITHUB_WEB_BASE}/settings/apps"
            report.update({"manifest": live_manifest, "callback_port": bound_port, "ok": False, "env_written": False, "error": str(exc), "remediation": f"Inspect {apps_url} in case the GitHub App was created before conversion failed, remove any partial App, and re-run."})
            return report
        manifest_perms = meta["permissions"]
        app_url = meta.get("html_url") or f"{GITHUB_WEB_BASE}/settings/apps/{meta['slug']}"
        report.update({"manifest": live_manifest, "callback_port": bound_port, "app_created": True, "app": meta})
        try: write_cloud_gate_env_atomic(target_output, {**creds, ENV_WEBHOOK_URL: valid_webhook, ENV_MANIFEST_PERMISSIONS: _format_perms(manifest_perms)}, home=base_home, expected_sig=runners._env_stat_sig(initial_st))  # noqa: E701
        except (OSError, AppCreateError) as exc:
            report.update({"ok": False, "env_written": False, "error": f"GitHub App was created (id={meta['app_id']}, slug={meta['slug']}), but saving {target_output} failed: {exc}", "remediation": f"Manage the created GitHub App at {app_url} (generate a new private key and rotate webhook secret, or delete the App) after fixing {target_output}."})
            return report
        report["env_written"] = True
        if manifest_perms != live_manifest["default_permissions"]:
            report.update({"ok": False, "error": f"GitHub App granted permissions ({_format_perms(manifest_perms)}) differ from requested manifest ({_format_perms(live_manifest['default_permissions'])})", "remediation": f"Saved 0600 credentials in {target_output}; reconcile App permissions at {app_url} before syncing to Railway."})
            return report
    if sync_railway:
        assert valid_r_svc is not None and valid_r_env is not None
        retry_cmd = _retry_railway_cmd(webhook_url=valid_webhook, output=target_output, service=valid_r_svc, environment=valid_r_env, allow_insecure_localhost=allow_insecure_localhost)
        ok_post, verified_host, err_post = _verify_railway_target(valid_webhook, manifest_perms=manifest_perms, service=valid_r_svc, environment=valid_r_env, run=runner, env=eff_env)
        if not ok_post:
            report.update({"ok": False, "error": err_post, "remediation": f"Saved 0600 credentials in {target_output}; inspect and reconcile Railway domain/variables manually before retrying by adding --confirm-railway-overwrite to: `{retry_cmd}`."})
            return report
        report["railway_sync"] = (rs := {**sync_railway_credentials(creds, service=valid_r_svc, environment=valid_r_env, run=runner, env=eff_env), "verified_host": verified_host})
        if not rs["ok"]:
            partial = f" Partial sync wrote {', '.join(rs['synced_keys'])}." if rs.get("synced_keys") else ""
            report.update({"ok": False, "error": rs["error"], "remediation": f"Saved 0600 credentials in {target_output}; verify Railway variables and retry without creating a new App by adding --confirm-railway-overwrite to: `{retry_cmd}`.{partial}"})
    return report
def render_app_create_text(report: Mapping[str, Any]) -> str:
    if report.get("error"): return "\n".join(["code-mower app create", f"error: {report['error']}", *([f"remediation: {report['remediation']}"] if report.get("remediation") else [])]) + "\n"  # noqa: E701
    dry_msg = "dry-run (pass --apply to retry Railway sync)" if report.get("manifest") is None else "dry-run (pass --apply to create GitHub App)"
    lines = ["code-mower app create", f"Mode: {dry_msg if report.get('dry_run') else 'applied'}", *([f"Target: {report['github_action_url']}"] if report.get("github_action_url") else []), f"Output: {report.get('output_path')} (0600; keys: {', '.join(report.get('credential_keys') or ())})"]
    if report.get("dry_run"): lines.extend([*(["Manifest:", json.dumps(report["manifest"], indent=2, sort_keys=True)] if report.get("manifest") is not None else []), *(f"- {a}" for a in (report.get("planned_actions") or ()))])  # noqa: E701
    else:
        app, rw = (report.get("app") if isinstance(report.get("app"), Mapping) else {}), (report.get("railway_sync") if isinstance(report.get("railway_sync"), Mapping) else {})
        lines.extend([f"App ID: {app.get('app_id')}  Slug: {app.get('slug') or 'unknown'}", *([f"App URL: {app['html_url']}"] if app.get("html_url") else []), *([f"Railway sync: {'applied' if rw.get('applied') else 'failed'} ({rw.get('service')}/{rw.get('environment')})"] if rw.get("enabled") else [])])
    return "\n".join(lines) + "\n"
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="code-mower app", description="Create and configure a GitHub App for Code Mower Cloud Gate.")
    create = parser.add_subparsers(dest="command", required=True).add_parser("create", help="Create a GitHub App via the 1-click GitHub App Manifest flow.")
    for fl in ("--allow-insecure-localhost", "--allow-checks-write", "--allow-actions-read", "--allow-contents-read", "--allow-auto-merge", "--force", "--sync-railway", "--confirm-railway-overwrite", "--retry-railway", "--no-browser", "--apply", "--json"): create.add_argument(fl, action="store_true")  # noqa: E701
    for fl, kw in (("--webhook-url", {"default": None}), ("--profile", {"choices": PROFILE_CHOICES, "default": DEFAULT_PROFILE}), ("--name", {"default": None}), ("--org", {"default": None}), ("--output", {"default": None}), ("--railway-service", {"default": None}), ("--railway-env", {"default": None}), ("--port", {"type": int, "default": 0}), ("--timeout", {"type": float, "default": DEFAULT_CALLBACK_TIMEOUT_SECONDS})): create.add_argument(fl, **kw)  # noqa: E701
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    try: report = run_app_create(webhook_url=args.webhook_url, allow_insecure_localhost=args.allow_insecure_localhost, profile=args.profile, allow_checks_write=args.allow_checks_write, allow_actions_read=args.allow_actions_read, allow_contents_read=args.allow_contents_read, allow_auto_merge=args.allow_auto_merge, name=args.name, org=args.org, output=args.output, force=args.force, sync_railway=args.sync_railway, confirm_railway_overwrite=args.confirm_railway_overwrite, retry_railway=args.retry_railway, railway_service=args.railway_service, railway_env=args.railway_env, port=args.port, timeout=args.timeout, no_browser=args.no_browser, apply=args.apply, on_ready=lambda u: print(f"Open {u} in your browser to create the GitHub App.", file=sys.stderr))  # noqa: E701
    except AppCreateError as exc:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "action": "app.create", "ok": False, "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_app_create_text(report), end="\n" if args.json else "", file=sys.stdout if (args.json or report.get("ok")) else sys.stderr)
    return 0 if report.get("ok") else 1
