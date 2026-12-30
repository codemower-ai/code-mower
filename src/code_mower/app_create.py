"""1-click GitHub App Manifest wizard (`code-mower app create`)."""
from __future__ import annotations

import argparse, base64, html, http.client, ipaddress, json, os, re, secrets, shutil, stat, subprocess, sys, threading, time, webbrowser  # noqa: E401
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib import error as urlerror, parse as urlparse, request as urlrequest
from . import __version__, fleet_exec, worker, worker_service
from .github_app import auth as github_app_auth, profiles as github_app_profiles
SCHEMA_VERSION, DEFAULT_APP_NAME_PREFIX, DEFAULT_HOMEPAGE_URL = "code_mower.app_create.v1", "code-mower-gate", "https://github.com/codemower-ai/code-mower"
DEFAULT_PROFILE, PROFILE_CHOICES = "shadow", ("shadow", "active", "active_pr_ops")
DEFAULT_OUTPUT_REL, DEFAULT_CALLBACK_TIMEOUT_SECONDS, DEFAULT_HTTP_TIMEOUT_SECONDS = Path(".config/code-mower/cloud-gate.env"), 300.0, 20.0
GITHUB_WEB_BASE, GITHUB_API_BASE = "https://github.com", "https://api.github.com"
ENV_APP_ID, ENV_APP_SLUG = "CODE_MOWER_GITHUB_APP_ID", "CODE_MOWER_GITHUB_APP_SLUG"
ENV_PRIVATE_KEY, ENV_PRIVATE_KEY_FILE = "CODE_MOWER_GITHUB_APP_PRIVATE_KEY", "CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE"
ENV_WEBHOOK_SECRET: str = "CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET"
CREDENTIAL_ENV_KEYS: tuple[str, ...] = (ENV_APP_ID, ENV_APP_SLUG, ENV_PRIVATE_KEY, ENV_WEBHOOK_SECRET)
_RAILWAY_CONFLICT_KEYS: tuple[str, ...] = (*CREDENTIAL_ENV_KEYS, ENV_PRIVATE_KEY_FILE, "CODE_MOWER_GITHUB_APP_INSTALLATION_ID", "CODE_MOWER_GITHUB_APP_INSTALLATION_IDS", "CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS", "CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_CREATORS")
_RAILWAY_PERM_KEYS: tuple[str, ...] = ("CODE_MOWER_GITHUB_APP_PROFILE", "CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE", "CODE_MOWER_GITHUB_APP_ACTIONS_READ", "CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ", "CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS", "CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE", "CODE_MOWER_GITHUB_APP_API_BASE_URL")
_ALLOWED_PERM_KEYS, _ALLOWED_PERM_LEVELS = frozenset({"actions", "checks", "contents", "issues", "metadata", "pull_requests", "statuses"}), frozenset({"read", "write"})
MANIFEST_BASE_EVENTS: tuple[str, ...] = ("check_run", "check_suite", "issue_comment", "pull_request", "pull_request_review", "status")
_MAX_APP_NAME_LEN, _MAX_PEM_BYTES, _MAX_SECRET_BYTES = 34, 32_768, 4096
_ORG_RE, _CODE_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z"), re.compile(r"\A[A-Za-z0-9._-]{1,256}\Z")
_HOST_LABEL_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_PEM_HEADER_RE, _PEM_FOOTER_RE = re.compile(r"\A-----" + r"BEGIN ((?:RSA )?PRIVATE KEY)" + r"-----\Z"), re.compile(r"\A-----" + r"END ((?:RSA )?PRIVATE KEY)" + r"-----\Z")
_LOCALHOST_HOSTS, _DARWIN_ROOT_SYMLINKS = frozenset({"localhost", "127.0.0.1", "::1"}), frozenset({Path("/var"), Path("/tmp")})
HttpPostFn, RunFn = Callable[[str, Mapping[str, str], float], tuple[int | None, bytes, str | None]], Callable[..., subprocess.CompletedProcess[str]]
BrowserFn, ReadyFn = Callable[[str], bool], Callable[[str], None]
class AppCreateError(RuntimeError): pass  # noqa: E701
def _req(cond: object, msg: str, val: Any = None) -> Any:
    if not cond: raise AppCreateError(msg)  # noqa: E701
    return val
def _is_valid_webhook_host(host: str) -> bool:
    try: ipaddress.ip_address(host); return True  # noqa: E701, E702
    except ValueError: pass  # noqa: E701
    return 1 <= len(host) <= 253 and not host.startswith(".") and not host.endswith(".") and all(bool(_HOST_LABEL_RE.fullmatch(lbl)) for lbl in host.split("."))
def validate_webhook_url(raw: str, *, allow_insecure_localhost: bool = False) -> str:
    cleaned = raw.strip() if isinstance(raw, str) else ""
    _req(cleaned and "\\" not in cleaned and "?" not in cleaned and "#" not in cleaned and not any(ord(c) <= 32 or ord(c) >= 127 for c in cleaned), "webhook URL must be a valid non-empty printable ASCII URL without query or fragment")
    try: parsed = urlparse.urlsplit(cleaned); port = parsed.port  # noqa: E701, E702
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
    params = urlparse.parse_qs(query, keep_blank_values=True, strict_parsing=False)
    states, codes = params.get("state") or [], params.get("code") or []
    _req(len(states) == 1 and bool(states[0]) and states[0].isascii() and secrets.compare_digest(states[0], expected_state), "CSRF state validation failed on GitHub App callback")
    _req(len(codes) == 1 and bool(codes[0]), "missing or duplicate code parameter on GitHub App callback")
    return validate_conversion_code(codes[0])
def _default_http_req(method: str, url: str, headers: Mapping[str, str], timeout: float) -> tuple[int | None, bytes, str | None]:
    req = urlrequest.Request(url, data=(b"" if method == "POST" else None), method=method, headers=dict(headers))
    try:
        with urlrequest.build_opener(worker._NoRedirectHandler()).open(req, timeout=timeout) as resp:
            status, raw = int(getattr(resp, "status", 200)), resp.read(worker.MAX_RESPONSE_BYTES + 1)
    except urlerror.HTTPError as exc:
        with suppress(Exception): exc.close()  # noqa: E701
        return int(exc.code), b"", None
    except worker.WorkerControlPlaneError as exc: return exc.status_code, b"", str(exc)  # noqa: E701
    except (urlerror.URLError, http.client.HTTPException, OSError, TimeoutError) as exc: return None, b"", type(exc).__name__  # noqa: E701
    return (status, b"", f"response exceeded {worker.MAX_RESPONSE_BYTES} bytes") if len(raw) > worker.MAX_RESPONSE_BYTES else (status, raw, None)
def _gh_api_json(method: str, url: str, *, extra_headers: Mapping[str, str] | None = None, http_fn: HttpPostFn | None = None, timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS, ok_statuses: frozenset[int] = frozenset({200}), label: str = "GitHub API") -> dict[str, Any]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": f"code-mower/{__version__}", **(extra_headers or {})}
    status, raw, err = (_default_http_req(method, url, headers, timeout) if http_fn is None else http_fn(url, headers, timeout))
    _req(err is None, f"{label} request failed ({err})"); _req(status in ok_statuses, f"{label} failed with HTTP {status}")  # noqa: E702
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
    raw_id, raw_owner, raw_events = payload.get("id"), payload.get("owner"), payload.get("events")
    _req(type(raw_id) is int and raw_id > 0, "GitHub App manifest conversion response missing positive integer id")
    owner_login, owner_type = (raw_owner.get("login"), raw_owner.get("type")) if isinstance(raw_owner, Mapping) else (None, None)
    _req(isinstance(owner_login, str) and bool(owner_login) and owner_login == owner_login.strip() and bool(_ORG_RE.fullmatch(owner_login)) and owner_type in ("User", "Organization"), "GitHub App manifest conversion response missing valid owner.login or owner.type")
    _req(isinstance(raw_events, list) and all(isinstance(e, str) and bool(e) and e == e.strip() for e in raw_events), "GitHub App manifest conversion response missing valid events list")
    hook_url, hook_active = None, True
    if "hook_attributes" in payload and payload["hook_attributes"] is not None:
        ha = _req(isinstance(payload["hook_attributes"], Mapping), "GitHub App manifest conversion response has malformed hook_attributes", payload["hook_attributes"])
        hook_url = _req(isinstance(ha.get("url"), str) and bool(ha["url"].strip()), "GitHub App manifest conversion response missing hook_attributes.url", ha.get("url")).strip()
        _req(ha.get("active") is None or isinstance(ha.get("active"), bool), "GitHub App manifest conversion response has malformed hook_attributes.active"); hook_active = ha.get("active") is not False  # noqa: E702
    app_slug, granted_perms, granted_events = _validate_app_slug(payload.get("slug")), _validate_perms_map(payload.get("permissions"), label="GitHub App conversion response permissions"), sorted(set(raw_events))
    pem, raw_secret = _normalize_pem(payload.get("pem")), payload.get("webhook_secret")
    _req(isinstance(raw_secret, str) and len(raw_secret.encode("utf-8")) <= _MAX_SECRET_BYTES, "GitHub App manifest conversion response missing valid webhook_secret")
    try: webhook_secret = worker._validate_secret_token(raw_secret, ENV_WEBHOOK_SECRET)  # noqa: E701
    except worker.WorkerError as exc: raise AppCreateError(str(exc)) from None  # noqa: E701
    return {ENV_APP_ID: str(raw_id), ENV_APP_SLUG: app_slug, ENV_PRIVATE_KEY: pem, ENV_WEBHOOK_SECRET: webhook_secret}, {"app_id": raw_id, "slug": app_slug, "owner": owner_login, "owner_type": owner_type, "permissions": granted_perms, "events": granted_events, "_hook_url_inline": hook_url, "webhook_active": hook_active, **{k: (payload.get(k) if isinstance(payload.get(k), str) else None) for k in ("name", "html_url")}}
def _fetch_app_hook_url(creds: Mapping[str, str], *, http_get: HttpPostFn | None = None, timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS) -> tuple[str | None, bool, str | None]:
    try: cfg = _gh_api_json("GET", f"{GITHUB_API_BASE}/app/hook/config", extra_headers={"Authorization": f"Bearer {github_app_auth.mint_app_jwt(creds[ENV_APP_ID], creds[ENV_PRIVATE_KEY])}"}, http_fn=http_get, timeout=timeout, label="GitHub App webhook config")  # noqa: E701
    except (github_app_auth.GitHubAppAuthError, AppCreateError) as exc: return None, False, str(exc)  # noqa: E701
    if not (url := cfg.get("url").strip() if isinstance(cfg.get("url"), str) else ""): return None, False, "GitHub App webhook config missing url"  # noqa: E701
    if not (isinstance(ct := cfg.get("content_type"), str) and ct.strip().lower() == "json"): return None, False, "GitHub App webhook config content_type must be 'json'"  # noqa: E701
    raw_ins = cfg.get("insecure_ssl")
    return url, (raw_ins == "0" or (type(raw_ins) is int and raw_ins == 0) or raw_ins is False), None
def format_cloud_gate_env(creds: Mapping[str, str]) -> bytes:
    app_id, app_slug, pem_escaped = _validate_app_id(creds.get(ENV_APP_ID)), _validate_app_slug(creds.get(ENV_APP_SLUG)), _normalize_pem(creds[ENV_PRIVATE_KEY]).rstrip("\n").replace("\n", "\\n")
    try: secret_line = worker_service._format_env_line(ENV_WEBHOOK_SECRET, worker._validate_secret_token(creds[ENV_WEBHOOK_SECRET], ENV_WEBHOOK_SECRET))  # noqa: E701
    except (worker.WorkerError, worker_service.WorkerServiceError) as exc: raise AppCreateError(str(exc)) from None  # noqa: E701
    return f'{ENV_APP_ID}={app_id}\n{ENV_APP_SLUG}={app_slug}\n{ENV_PRIVATE_KEY}="{pem_escaped}"\n{secret_line}\n'.encode("utf-8")
def _assert_posix_secret_fs() -> None: _req(os.name == "posix", "code-mower app create requires a POSIX host to enforce 0600 secret file permissions")  # noqa: E704
def _validate_ancestors(parent: Path, *, home: Path | None) -> None:
    abs_p, abs_h = Path(os.path.abspath(str(parent))), (Path(os.path.abspath(str(home))) if home is not None else None)
    cur = Path(abs_p.anchor)
    for part in abs_p.parts[1:]:
        cur, created = cur / part, False
        try: st = os.lstat(cur)  # noqa: E701
        except FileNotFoundError:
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
def _resolve_output_path(output: str | Path | None, *, home: Path) -> Path:
    if output is None: resolved = Path(os.path.abspath(str(home / DEFAULT_OUTPUT_REL)))  # noqa: E701
    else:
        raw = str(output).strip()
        _req(bool(raw) and ".." not in Path(raw).parts, f"refusing empty or '..' path traversal in --output: {output}")
        try: resolved = Path(os.path.abspath(str(fleet_exec._expand_path(raw, home=home))))  # noqa: E701
        except fleet_exec.RunnerError as exc: raise AppCreateError(str(exc)) from exc  # noqa: E701
    _req(bool(resolved.name) and resolved.name not in {".", ".."} and len(f".{resolved.name}.tmp.{'0' * 16}".encode("utf-8")) <= 255, f"output filename is empty or too long for atomic temp file creation: {resolved.name!r}")
    return resolved
def _preflight_output_dir(path: Path, *, home: Path) -> None:
    _assert_posix_secret_fs()
    try:
        _validate_ancestors(path.parent, home=home)
        dir_fd = fleet_exec._open_safe_dir(path.parent, "cloud-gate env directory")
        try:
            with suppress(OSError, ValueError): _req(len(f".{path.name}.tmp.{'0' * 16}".encode("utf-8")) <= os.fpathconf(dir_fd, "PC_NAME_MAX"), f"output filename exceeds directory NAME_MAX for atomic temp file: {path.name!r}")  # noqa: E701
        finally:
            with suppress(OSError): os.close(dir_fd)  # noqa: E701
        _req(os.access(path.parent, os.W_OK), f"cloud-gate env directory is not writable: {path.parent}")
    except (OSError, worker_service.WorkerServiceError, fleet_exec.RunnerError) as exc: raise AppCreateError(str(exc)) from exc  # noqa: E701
def write_cloud_gate_env_atomic(path: Path, creds: Mapping[str, str], *, home: Path, expected_sig: tuple[int, int, int, int, int] | None) -> None:
    _preflight_output_dir(path, home=home)
    try: fleet_exec._atomic_write_secret_env(path, format_cloud_gate_env(creds), expected_sig=expected_sig)  # noqa: E701
    except fleet_exec.RunnerError as exc: raise AppCreateError(str(exc)) from exc  # noqa: E701
def _railway_set_command(key: str, *, project: str | None, service: str, environment: str, skip_deploys: bool = False) -> list[str]:
    return ["railway", "variable", "set", key, "--stdin", *(["--skip-deploys"] if skip_deploys else []), *(["--project", project] if project else []), "--service", service, "--environment", environment]
def sync_railway_credentials(creds: Mapping[str, str], *, project: str, service: str, environment: str, run: RunFn, env: Mapping[str, str], timeout: float = 30.0) -> dict[str, Any]:
    synced_keys, commands, base = [], [], {"enabled": True, "project": project, "service": service, "environment": environment}
    for idx, key in enumerate(CREDENTIAL_ENV_KEYS):
        commands.append(cmd := _railway_set_command(key, project=project, service=service, environment=environment, skip_deploys=(idx < len(CREDENTIAL_ENV_KEYS) - 1)))
        try: proc = run(cmd, shell=False, capture_output=True, text=True, check=False, timeout=timeout, input=creds[key], env=dict(env))  # noqa: E701
        except (OSError, subprocess.SubprocessError) as exc: return {**base, "applied": False, "ok": False, "synced_keys": synced_keys, "failed_key": key, "commands": commands, "error": f"railway CLI failed for {key} ({type(exc).__name__})"}  # noqa: E701
        if proc.returncode != 0: return {**base, "applied": False, "ok": False, "synced_keys": synced_keys, "failed_key": key, "exit_code": proc.returncode, "commands": commands, "error": f"railway variable set failed for {key} (exit {proc.returncode})"}  # noqa: E701
        synced_keys.append(key)
    return {**base, "applied": True, "ok": True, "synced_keys": synced_keys, "commands": commands}
def _allowed_callback_hosts(bound_port: int) -> frozenset[str]:
    hosts = {f"127.0.0.1:{bound_port}", f"localhost:{bound_port}"}
    if bound_port == 80:
        hosts.update({"127.0.0.1", "localhost"})
    return frozenset(hosts)
def _is_allowed_callback_host(host_headers: Sequence[str] | None, bound_port: int) -> bool:
    return bool(host_headers) and len(host_headers) == 1 and host_headers[0].strip().lower() in _allowed_callback_hosts(bound_port)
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
            if not _is_allowed_callback_host(self.headers.get_all("Host"), holder["port"]): return self._send(403, b"Forbidden host.\n", "text/plain; charset=utf-8")  # noqa: E701
            parsed = urlparse.urlsplit(self.path)
            if parsed.path == "/start":
                toks = urlparse.parse_qs(parsed.query, keep_blank_values=True).get("token") or []
                with lock:
                    ok_tok = len(toks) == 1 and bool(toks[0]) and toks[0].isascii() and secrets.compare_digest(toks[0], launch_token) and not holder["launch_used"]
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
    thread: threading.Thread | None = None
    try:
        bound_port = int(server.server_address[1])
        manifest = build_manifest(name=name, webhook_url=webhook_url, redirect_url=f"http://127.0.0.1:{bound_port}/callback", profile=profile, allow_checks_write=allow_checks_write, allow_actions_read=allow_actions_read, allow_contents_read=allow_contents_read, allow_auto_merge=allow_auto_merge)
        holder.update({"port": bound_port, "form_html": render_manifest_form_html(action_url=action_url, manifest=manifest, nonce=nonce)})
        start_url = f"http://127.0.0.1:{bound_port}/start?{urlparse.urlencode({'token': launch_token})}"
        (thread := threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)).start()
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
        if thread is not None: server.shutdown(); thread.join(timeout=2.0)  # noqa: E701, E702
        server.server_close()
def _resolve_railway_project_id(*, project: str | None, run: RunFn, env: Mapping[str, str], timeout: float = 15.0) -> tuple[bool, str | None, str | None]:
    if project is not None: return True, project, None  # noqa: E701
    try: proc = run(["railway", "status", "--json"], shell=False, capture_output=True, text=True, check=False, timeout=timeout, stdin=subprocess.DEVNULL, env=dict(env))  # noqa: E701
    except (OSError, subprocess.SubprocessError) as exc: return False, None, f"railway status failed ({type(exc).__name__})"  # noqa: E701
    if proc.returncode != 0: return False, None, f"railway status failed (exit {proc.returncode}); link a project or pass --railway-project"  # noqa: E701
    try: parsed = json.loads(proc.stdout or "")  # noqa: E701
    except ValueError: return False, None, "railway status returned invalid JSON"  # noqa: E701
    nested_pid = parsed["project"].get("id") if (isinstance(parsed, Mapping) and isinstance(parsed.get("project"), Mapping)) else None
    raw_pids = [v for v in ((parsed.get("id"), parsed.get("projectId"), parsed.get("project_id"), nested_pid) if isinstance(parsed, Mapping) else ()) if v is not None and v != ""]
    if not raw_pids or any(not isinstance(v, str) for v in raw_pids) or len({v.strip() for v in raw_pids}) > 1:
        raw_pid = None
    else:
        raw_pid = raw_pids[0]
    try: valid_pid = worker_service._validate_railway_name(raw_pid, flag="railway project id") if isinstance(raw_pid, str) else None  # noqa: E701
    except worker_service.WorkerServiceError: valid_pid = None  # noqa: E701
    return (True, valid_pid, None) if valid_pid else (False, None, "railway status returned missing or invalid project id; pass --railway-project")
def _pick_alias(mapping: Mapping[str, Any], camel: str, snake: str) -> Any:
    has_c, has_s = (camel in mapping and mapping[camel] is not None), (snake in mapping and mapping[snake] is not None)
    if has_c and has_s and mapping[camel] != mapping[snake]: return None  # noqa: E701
    return mapping[camel] if has_c else mapping.get(snake)
def _is_verified_custom_domain(entry: Mapping[str, Any]) -> bool:
    st = entry.get("status")
    if not isinstance(st, Mapping): return False  # noqa: E701
    cert_status, recs = _pick_alias(st, "certificateStatus", "certificate_status"), _pick_alias(st, "dnsRecords", "dns_records")
    return isinstance(cert_status, str) and cert_status.strip().upper() == "CERTIFICATE_STATUS_TYPE_VALID" and isinstance(recs, list) and bool(recs) and all(isinstance(r, Mapping) and isinstance(rs := r.get("status"), str) and rs.strip().upper() == "DNS_RECORD_STATUS_PROPAGATED" for r in recs)
def _verify_railway_domain(webhook_url: str, *, project: str, service: str, environment: str, run: RunFn, env: Mapping[str, str], timeout: float = 15.0) -> tuple[bool, str]:
    expected_host, cmd = (urlparse.urlsplit(webhook_url).hostname or "").strip().lower().rstrip("."), ["railway", "domain", "list", "--project", project, "--service", service, "--environment", environment, "--json"]
    try: proc = run(cmd, shell=False, capture_output=True, text=True, check=False, timeout=timeout, stdin=subprocess.DEVNULL, env=dict(env))  # noqa: E701
    except (OSError, subprocess.SubprocessError) as exc: return False, f"railway domain list failed ({type(exc).__name__})"  # noqa: E701
    if proc.returncode != 0: return False, f"railway domain list failed for service {service!r} in environment {environment!r} (exit {proc.returncode})"  # noqa: E701
    try: parsed = json.loads(proc.stdout or "")  # noqa: E701
    except ValueError: return False, f"railway domain list returned invalid JSON for service {service!r}"  # noqa: E701
    if not isinstance(parsed, Mapping): return False, f"railway domain list returned unexpected JSON for service {service!r}"  # noqa: E701
    hosts: set[str] = set()
    for is_service, camel, snake in ((True, "serviceDomains", "service_domains"), (False, "customDomains", "custom_domains")):
        c_val, s_val = parsed.get(camel), parsed.get(snake)
        for key, val in ((camel, c_val), (snake, s_val)):
            if val is not None and not isinstance(val, list): return False, f"railway domain list returned malformed {key} for service {service!r}"  # noqa: E701
        if c_val is not None and s_val is not None and c_val != s_val: return False, f"railway domain list returned conflicting {camel}/{snake} for service {service!r}"  # noqa: E701
        entries = c_val if c_val is not None else s_val
        hosts.update(d.strip().lower().rstrip(".") for e in (entries or ()) if isinstance(e, Mapping) and (is_service or _is_verified_custom_domain(e)) and isinstance(d := e.get("domain"), str) and d.strip().rstrip("."))
    return (True, expected_host) if expected_host in hosts else (False, f"Railway service {service!r} ({environment!r}) verified domains do not match webhook hostname {expected_host!r}")
def _railway_list_vars(*, project: str, service: str, environment: str, run: RunFn, env: Mapping[str, str], timeout: float = 15.0) -> tuple[bool, dict[str, str | None], str | None]:
    cmd = ["railway", "variable", "list", "--project", project, "--service", service, "--environment", environment, "--json"]
    try: proc = run(cmd, shell=False, capture_output=True, text=True, check=False, timeout=timeout, stdin=subprocess.DEVNULL, env=dict(env))  # noqa: E701
    except (OSError, subprocess.SubprocessError) as exc: return False, {}, f"railway variable list failed ({type(exc).__name__})"  # noqa: E701
    if proc.returncode != 0: return False, {}, f"railway variable list failed for service {service!r} in environment {environment!r} (exit {proc.returncode})"  # noqa: E701
    try: parsed = json.loads(proc.stdout or "")  # noqa: E701
    except ValueError: return False, {}, f"railway variable list returned invalid JSON for service {service!r}"  # noqa: E701
    if not isinstance(parsed, Mapping) or not all(isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in parsed.items()): return False, {}, f"railway variable list returned unexpected JSON schema for service {service!r}"  # noqa: E701
    return True, dict(parsed), None
def _rw_truthy(rw_vars: Mapping[str, str | None], key: str) -> bool: return isinstance(v := rw_vars.get(key), str) and v.strip().lower() in {"1", "true", "yes", "on"}  # noqa: E704
def _railway_required_permissions(rw_vars: Mapping[str, str | None]) -> tuple[dict[str, str], set[str], str]:
    if sealed := [k for k in _RAILWAY_PERM_KEYS if k in rw_vars and rw_vars[k] is None]: raise github_app_profiles.PermissionProfileError(f"cannot verify sealed/null Railway permission setting(s): {', '.join(sealed)}")  # noqa: E701
    raw_prof = (rw_vars["CODE_MOWER_GITHUB_APP_PROFILE"] or "").strip().lower() if "CODE_MOWER_GITHUB_APP_PROFILE" in rw_vars else DEFAULT_PROFILE
    if raw_prof not in PROFILE_CHOICES: raise github_app_profiles.PermissionProfileError(f"invalid CODE_MOWER_GITHUB_APP_PROFILE; expected one of: {', '.join(PROFILE_CHOICES)}")  # noqa: E701
    prof = github_app_profiles.get_profile(raw_prof)
    cw, ar, par = _rw_truthy(rw_vars, "CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE"), _rw_truthy(rw_vars, "CODE_MOWER_GITHUB_APP_ACTIONS_READ"), _rw_truthy(rw_vars, "CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ")
    if par and not prof.allows_pr_ops: raise github_app_profiles.PermissionProfileError(f"CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ requires push webhooks (contents:read), which is incompatible with least-privilege profile {prof.name!r}; disable it on Railway or switch Railway to active_pr_ops")  # noqa: E701
    cr = par or _rw_truthy(rw_vars, "CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS")
    req = prof.token_request_permissions(allow_checks_write=cw, allow_actions_read=ar, allow_contents_read=cr)
    if _rw_truthy(rw_vars, "CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE"):
        if not prof.allows_pr_ops: raise github_app_profiles.PermissionProfileError("CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE requires active_pr_ops")  # noqa: E701
        req["contents"] = "write"
    req_events = {*MANIFEST_BASE_EVENTS, *({"workflow_run"} if ar else ()), *({"push"} if "contents" in req else ())}
    flags = [f"--profile {prof.name}", *(["--allow-checks-write"] if (cw and "checks" in prof.optional_permissions) else []), *(["--allow-actions-read"] if ar else []), *(["--allow-contents-read"] if req.get("contents") == "read" else []), *(["--allow-auto-merge"] if req.get("contents") == "write" else [])]
    return req, req_events, " ".join(flags)
def _verify_railway_target(webhook_url: str, *, manifest_perms: Mapping[str, str], manifest_events: Sequence[str], project: str, service: str, environment: str, run: RunFn, env: Mapping[str, str]) -> tuple[bool, str | None, str | None]:
    if (pw := urlparse.urlsplit(webhook_url)).scheme != "https" or pw.port not in (None, 443): return False, None, "refusing --sync-railway: Railway public domains require https:// on default port 443"  # noqa: E701
    dom_ok, dom_detail = _verify_railway_domain(webhook_url, project=project, service=service, environment=environment, run=run, env=env)
    if not dom_ok: return False, None, f"refusing --sync-railway: {dom_detail}"  # noqa: E701
    vars_ok, rw_vars, vars_err = _railway_list_vars(project=project, service=service, environment=environment, run=run, env=env)
    if not vars_ok: return False, None, f"refusing --sync-railway: {vars_err}"  # noqa: E701
    if conflicts := [k for k in _RAILWAY_CONFLICT_KEYS if k in rw_vars]: return False, None, f"refusing --sync-railway: Railway already defines existing/conflicting {', '.join(conflicts)}; remove or update manually instead of bootstrapping over an existing App"  # noqa: E701
    if "CODE_MOWER_GITHUB_APP_API_BASE_URL" in rw_vars and (rw_vars["CODE_MOWER_GITHUB_APP_API_BASE_URL"] or "").strip().rstrip("/") != GITHUB_API_BASE: return False, None, f"refusing --sync-railway: Railway sets CODE_MOWER_GITHUB_APP_API_BASE_URL to an endpoint other than {GITHUB_API_BASE}"  # noqa: E701
    try: req_perms, req_events, flag_hint = _railway_required_permissions(rw_vars)  # noqa: E701
    except github_app_profiles.PermissionProfileError as exc: return False, None, f"refusing --sync-railway: Railway service has invalid Cloud Gate permission settings ({exc})"  # noqa: E701
    if missing := [f"{k}:{v}" for k, v in sorted(req_perms.items()) if github_app_profiles._LEVEL_RANK.get(manifest_perms.get(k, "none"), 0) < github_app_profiles._LEVEL_RANK.get(v, 0)]: return False, None, f"refusing --sync-railway: Railway requires permissions {', '.join(missing)} not granted by this App manifest (re-run with {flag_hint})"  # noqa: E701
    if missing_ev := sorted(req_events - set(manifest_events)): return False, None, f"refusing --sync-railway: Railway requires webhook event(s) {', '.join(missing_ev)} not subscribed by this App manifest (re-run with {flag_hint})"  # noqa: E701
    return True, dom_detail, None
def run_app_create(*, webhook_url: str | None = None, allow_insecure_localhost: bool = False, profile: str = DEFAULT_PROFILE, allow_checks_write: bool = False, allow_actions_read: bool = False, allow_contents_read: bool = False, allow_auto_merge: bool = False, name: str | None = None, org: str | None = None, output: str | Path | None = None, force: bool = False, sync_railway: bool = False, confirm_railway_overwrite: bool = False, railway_project: str | None = None, railway_service: str | None = None, railway_env: str | None = None, port: int = 0, timeout: float = DEFAULT_CALLBACK_TIMEOUT_SECONDS, no_browser: bool = False, apply: bool = False, http_post: HttpPostFn | None = None, http_get: HttpPostFn | None = None, run: RunFn | None = None, open_browser: BrowserFn | None = None, on_ready: ReadyFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> dict[str, Any]:
    eff_env, runner = (os.environ if env is None else env), (subprocess.run if run is None else run)
    try: base_home, valid_r_proj, valid_r_svc, valid_r_env, valid_timeout = worker_service._home(home, env), worker_service._validate_railway_name(railway_project, flag="--railway-project"), worker_service._validate_railway_name(railway_service, flag="--railway-service"), worker_service._validate_railway_name(railway_env, flag="--railway-env"), worker._pos_float(timeout, "timeout")  # noqa: E701
    except (worker_service.WorkerServiceError, worker.WorkerError) as exc: raise AppCreateError(str(exc)) from exc  # noqa: E701
    valid_name, valid_org, valid_port = validate_app_name(default_app_name() if name is None else name), validate_org(org), validate_port(port)
    _req(not confirm_railway_overwrite or sync_railway, "--confirm-railway-overwrite requires --sync-railway")
    _req(not sync_railway or (valid_r_svc is not None and valid_r_env is not None), "--sync-railway requires explicit --railway-service and --railway-env")
    valid_webhook = validate_webhook_url(webhook_url, allow_insecure_localhost=allow_insecure_localhost) if webhook_url is not None else _req(not apply, "--webhook-url is required with --apply", "https://example.invalid/webhook")
    if sync_railway and webhook_url is not None: _req((pw := urlparse.urlsplit(valid_webhook)).scheme == "https" and pw.port in (None, 443), "refusing --sync-railway: Railway public domains require https:// on default port 443")  # noqa: E701
    target_output = _resolve_output_path(output, home=base_home)
    initial_st = os.lstat(target_output) if os.path.lexists(target_output) else None
    _req(initial_st is None or (not stat.S_ISLNK(initial_st.st_mode) and stat.S_ISREG(initial_st.st_mode)), f"refusing symlinked or non-regular output file: {target_output}")
    _req(initial_st is None or force, f"output file already exists: {target_output} (pass --force to overwrite or choose a distinct --output path)")
    manifest = build_manifest(name=valid_name, webhook_url=valid_webhook, redirect_url=f"http://127.0.0.1:{valid_port}/callback", profile=profile, allow_checks_write=allow_checks_write, allow_actions_read=allow_actions_read, allow_contents_read=allow_contents_read, allow_auto_merge=allow_auto_merge)
    action_url_preview, last_idx = build_manifest_action_url(org=valid_org), len(CREDENTIAL_ENV_KEYS) - 1
    rw_commands = [_railway_set_command(k, project=valid_r_proj, service=valid_r_svc, environment=valid_r_env, skip_deploys=(i < last_idx)) for i, k in enumerate(CREDENTIAL_ENV_KEYS)] if (sync_railway and valid_r_svc and valid_r_env) else []
    report: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "action": "app.create", "ok": True, "dry_run": not apply, "profile": profile, "org": valid_org, "github_action_url": action_url_preview, "manifest": manifest, "output_path": str(target_output), "credential_keys": list(CREDENTIAL_ENV_KEYS), "railway_sync": {"enabled": sync_railway, "applied": False, "project": valid_r_proj, "service": valid_r_svc, "environment": valid_r_env, "commands": rw_commands}, "env_written": False}
    if not apply:
        rw_note = "" if confirm_railway_overwrite else " (--confirm-railway-overwrite required with --apply)"
        report["planned_actions"] = [f"Bind local 127.0.0.1:{valid_port} callback server with one-time launch token and CSRF state", f"POST GitHub App manifest to {action_url_preview}", f"Exchange callback code via POST {GITHUB_API_BASE}/app-manifests/{{code}}/conversions", f"Atomically write 0600 env file at {target_output} ({', '.join(CREDENTIAL_ENV_KEYS)})", *([f"Verify Railway project/domain and sync {', '.join(CREDENTIAL_ENV_KEYS)} via Railway CLI stdin to {valid_r_svc} ({valid_r_env}){rw_note}"] if sync_railway else [])]
        return report
    _assert_posix_secret_fs(); _verify_rs256_prereq(eff_env)  # noqa: E702
    _req(not sync_railway or confirm_railway_overwrite, "refusing --sync-railway without --confirm-railway-overwrite: sealed Railway variables may be omitted from `railway variable list`; verify the target service/environment and pass --confirm-railway-overwrite to write App credentials")
    _preflight_output_dir(target_output, home=base_home)
    pinned_r_proj: str | None = None
    if sync_railway:
        assert valid_r_svc is not None and valid_r_env is not None
        proj_ok, pinned_r_proj, proj_err = _resolve_railway_project_id(project=valid_r_proj, run=runner, env=eff_env)
        _req(proj_ok and pinned_r_proj is not None, f"refusing --sync-railway: {proj_err}"); assert pinned_r_proj is not None  # noqa: E702
        report["railway_sync"]["project"] = pinned_r_proj
        ok_pre, _, err_pre = _verify_railway_target(valid_webhook, manifest_perms=manifest["default_permissions"], manifest_events=manifest["default_events"], project=pinned_r_proj, service=valid_r_svc, environment=valid_r_env, run=runner, env=eff_env)
        _req(ok_pre, err_pre or "refusing --sync-railway")
    code, live_manifest, bound_port = _await_manifest_callback(port=valid_port, name=valid_name, webhook_url=valid_webhook, org=valid_org, state=secrets.token_urlsafe(32), profile=profile, allow_checks_write=allow_checks_write, allow_actions_read=allow_actions_read, allow_contents_read=allow_contents_read, allow_auto_merge=allow_auto_merge, no_browser=no_browser, timeout=valid_timeout, open_browser=open_browser, on_ready=on_ready)
    try: creds, meta = exchange_manifest_code(code, http_post=http_post)  # noqa: E701
    except AppCreateError as exc:
        apps_url = f"{GITHUB_WEB_BASE}/organizations/{valid_org}/settings/apps" if valid_org else f"{GITHUB_WEB_BASE}/settings/apps"
        report.update({"manifest": live_manifest, "callback_port": bound_port, "ok": False, "env_written": False, "error": str(exc), "remediation": f"Inspect {apps_url} in case the GitHub App was created before conversion failed, remove any partial App, and re-run."})
        return report
    granted_perms, inline_hook_url = meta["permissions"], meta.pop("_hook_url_inline", None)
    app_settings_url = f"{GITHUB_WEB_BASE}/organizations/{meta['owner']}/settings/apps/{meta['slug']}" if meta["owner_type"] == "Organization" else f"{GITHUB_WEB_BASE}/settings/apps/{meta['slug']}"
    actual_hook_url, hook_ssl_ok, hook_err = _fetch_app_hook_url(creds, http_get=http_get)
    hook_url_matches = actual_hook_url == valid_webhook and inline_hook_url in (None, valid_webhook)
    meta["webhook_url"] = valid_webhook if hook_url_matches else None
    report.update({"manifest": live_manifest, "callback_port": bound_port, "app_created": True, "app": meta})
    mismatch_err: str | None = None
    if valid_org is not None and (meta["owner"].lower() != valid_org.lower() or meta["owner_type"] != "Organization"): mismatch_err = f"GitHub App owner {meta['owner']!r} does not match requested --org {valid_org!r}"  # noqa: E701
    elif valid_org is None and meta["owner_type"] != "User": mismatch_err = f"GitHub App owner {meta['owner']!r} is not a personal user account (pass --org if targeting an organization)"  # noqa: E701
    elif hook_err is not None: mismatch_err = f"failed to verify created GitHub App webhook URL: {hook_err}"  # noqa: E701
    elif not meta["webhook_active"] or not hook_url_matches or (urlparse.urlsplit(valid_webhook).scheme == "https" and not hook_ssl_ok): mismatch_err = f"GitHub App webhook configuration (url_matches={hook_url_matches}, active={meta['webhook_active']}, tls_verify={hook_ssl_ok}) does not match requested --webhook-url {valid_webhook!r}"  # noqa: E701
    elif granted_perms != live_manifest["default_permissions"]: mismatch_err = f"GitHub App granted permissions ({_format_perms(granted_perms)}) differ from requested manifest ({_format_perms(live_manifest['default_permissions'])})"  # noqa: E701
    elif missing_events := sorted(set(live_manifest["default_events"]) - set(meta["events"])): mismatch_err = f"GitHub App is missing required webhook event subscription(s): {', '.join(missing_events)}"  # noqa: E701
    if mismatch_err is not None:
        report.update({"ok": False, "env_written": False, "error": mismatch_err, "remediation": f"Did not modify {target_output} or sync Railway; inspect, update, or delete the created App at {app_settings_url} (generate a new private key and rotate the webhook secret if keeping it) before updating credentials."})
        return report
    try: write_cloud_gate_env_atomic(target_output, creds, home=base_home, expected_sig=fleet_exec._env_stat_sig(initial_st))  # noqa: E701
    except (OSError, AppCreateError) as exc:
        report.update({"ok": False, "env_written": False, "error": f"GitHub App was created (id={meta['app_id']}, slug={meta['slug']}), but saving {target_output} failed: {exc}", "remediation": f"Manage the created GitHub App at {app_settings_url} (generate a new private key and rotate webhook secret, or delete the App) after fixing {target_output}."})
        return report
    report["env_written"] = True
    if sync_railway:
        assert valid_r_svc is not None and valid_r_env is not None and pinned_r_proj is not None
        ok_post, verified_host, err_post = _verify_railway_target(valid_webhook, manifest_perms=granted_perms, manifest_events=meta["events"], project=pinned_r_proj, service=valid_r_svc, environment=valid_r_env, run=runner, env=eff_env)
        if not ok_post:
            report.update({"ok": False, "error": err_post, "remediation": f"Saved 0600 credentials in {target_output}; do not upload them to Railway service {valid_r_svc!r} ({valid_r_env!r}) until you resolve the Railway domain, conflicting variables, or permission mismatch and confirm target ownership."})
            return report
        report["railway_sync"] = (rs := {**sync_railway_credentials(creds, project=pinned_r_proj, service=valid_r_svc, environment=valid_r_env, run=runner, env=eff_env), "verified_host": verified_host})
        if not rs["ok"]:
            partial = f" Partial sync wrote {', '.join(rs['synced_keys'])}." if rs.get("synced_keys") else ""
            report.update({"ok": False, "error": rs["error"], "remediation": f"Saved 0600 credentials in {target_output}; do not re-run `code-mower app create` (which creates a new App). Upload {', '.join(CREDENTIAL_ENV_KEYS)} from {target_output} directly to verified Railway project {pinned_r_proj!r} service {valid_r_svc!r} ({valid_r_env!r}).{partial}"})
    return report
def render_app_create_text(report: Mapping[str, Any]) -> str:
    if report.get("error"): return "\n".join(["code-mower app create", f"error: {report['error']}", *([f"remediation: {report['remediation']}"] if report.get("remediation") else [])]) + "\n"  # noqa: E701
    lines = ["code-mower app create", f"Mode: {'dry-run (pass --apply to create GitHub App)' if report.get('dry_run') else 'applied'}", *([f"Target: {report['github_action_url']}"] if report.get("github_action_url") else []), f"Output: {report.get('output_path')} (0600; keys: {', '.join(report.get('credential_keys') or ())})"]
    if report.get("dry_run"): lines.extend(["Manifest:", json.dumps(report["manifest"], indent=2, sort_keys=True), *(f"- {a}" for a in (report.get("planned_actions") or ()))])  # noqa: E701
    else:
        app, rw = (report.get("app") if isinstance(report.get("app"), Mapping) else {}), (report.get("railway_sync") if isinstance(report.get("railway_sync"), Mapping) else {})
        lines.extend([f"App ID: {app.get('app_id')}  Slug: {app.get('slug') or 'unknown'}", *([f"App URL: {app['html_url']}"] if app.get("html_url") else []), *([f"Railway sync: {'applied' if rw.get('applied') else 'failed'} ({rw.get('service')}/{rw.get('environment')})"] if rw.get("enabled") else [])])
    return "\n".join(lines) + "\n"
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="code-mower app", description="Create and configure a GitHub App for Code Mower Cloud Gate.", allow_abbrev=False)
    create = parser.add_subparsers(dest="command", required=True).add_parser("create", help="Create a GitHub App via the 1-click GitHub App Manifest flow.", allow_abbrev=False)
    for fl in ("--allow-insecure-localhost", "--allow-checks-write", "--allow-actions-read", "--allow-contents-read", "--allow-auto-merge", "--force", "--sync-railway", "--confirm-railway-overwrite", "--no-browser", "--apply", "--json"): create.add_argument(fl, action="store_true")  # noqa: E701
    for fl, kw in (("--webhook-url", {"default": None}), ("--profile", {"choices": PROFILE_CHOICES, "default": DEFAULT_PROFILE}), ("--name", {"default": None}), ("--org", {"default": None}), ("--output", {"default": None}), ("--railway-project", {"default": None}), ("--railway-service", {"default": None}), ("--railway-env", {"default": None}), ("--port", {"type": int, "default": 0}), ("--timeout", {"type": float, "default": DEFAULT_CALLBACK_TIMEOUT_SECONDS})): create.add_argument(fl, **kw)  # noqa: E701
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    try: report = run_app_create(webhook_url=args.webhook_url, allow_insecure_localhost=args.allow_insecure_localhost, profile=args.profile, allow_checks_write=args.allow_checks_write, allow_actions_read=args.allow_actions_read, allow_contents_read=args.allow_contents_read, allow_auto_merge=args.allow_auto_merge, name=args.name, org=args.org, output=args.output, force=args.force, sync_railway=args.sync_railway, confirm_railway_overwrite=args.confirm_railway_overwrite, railway_project=args.railway_project, railway_service=args.railway_service, railway_env=args.railway_env, port=args.port, timeout=args.timeout, no_browser=args.no_browser, apply=args.apply, on_ready=lambda u: print(f"Open {u} in your browser to create the GitHub App.", file=sys.stderr))  # noqa: E701
    except AppCreateError as exc:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "action": "app.create", "ok": False, "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_app_create_text(report), end="\n" if args.json else "", file=sys.stdout if (args.json or report.get("ok")) else sys.stderr)
    return 0 if report.get("ok") else 1
