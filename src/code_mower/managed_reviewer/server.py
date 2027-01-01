"""Stateless, split-privilege HTTP server for the Code Mower Managed Reviewer."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import re
import signal
import threading
import time
from typing import Any
from urllib.error import URLError

from code_mower.github_app.auth import GitHubAppAuthError, mint_app_jwt
from code_mower.managed_reviewer import (
    AnthropicManagedAdapter, HttpResponse, HttpTransport, ManagedReviewResult, OpenAIManagedAdapter,
    collect_api_compare_diff, collect_api_pr_diff, select_managed_lanes, sign_evidence_envelope,
)
from code_mower.managed_reviewer.diff_collector import default_http_transport, is_https_url, is_strict_int, strict_json_loads

MAX_REQUEST_BYTES, S2S_MAX_AGE_SECONDS, S2S_MAX_FUTURE_SKEW_SECONDS = 65_536, 60, 5
MAX_REPLAY_CACHE_ENTRIES, REQUEST_TIMEOUT_SECONDS, DEFAULT_PORT = 4096, 30.0, 8080
HEADER_TIMESTAMP, HEADER_SIGNATURE = "X-Code-Mower-Timestamp", "X-Code-Mower-Signature"
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE, _FULL_SHA_RE, _SHA256_RE = re.compile(r"^[0-9a-fA-F]{7,64}$"), re.compile(r"^[0-9a-fA-F]{40}$"), re.compile(r"^[0-9a-f]{64}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_REQUIRED_REVIEW_KEYS = frozenset({
    "tenant_id", "installation_id", "repository_id", "repo_full_name",
    "pr_number", "head_sha", "evaluation_kind", "builder_vendors",
})
_REQUIRED_REPLAY_KEYS = _REQUIRED_REVIEW_KEYS | {"replay_run_id", "base_sha"}
_POST_TASK_PATHS = frozenset({"/tasks/review", "/tasks/evaluate-replay"})
_LIVE_EVALUATION_KINDS = frozenset({"live_shadow", "live_enforced"})
_ALLOWED_TOKEN_PERMS = frozenset({("pull_requests", "read"), ("metadata", "read")})
_ALLOWED_REPLAY_TOKEN_PERMS = frozenset({("contents", "read"), ("metadata", "read")})
_LOG = logging.getLogger(__name__)
TokenProvider = Callable[[int, int, str], str]


def parse_port(raw: str | None) -> int:
    text = (raw if raw is not None else str(DEFAULT_PORT)).strip()
    if not text or len(text) > 5 or not text.isascii() or not text.isdigit() or not (1 <= int(text) <= 65535):
        raise ValueError("PORT must be an integer between 1 and 65535")
    return int(text)


def _is_valid_repo_slug(slug: str) -> bool:
    return bool(_REPO_SLUG_RE.fullmatch(slug)) and not set(slug.split("/", 1)).intersection({".", ".."})


@dataclass(frozen=True, slots=True)
class ManagedReviewerConfig:
    """Environment-derived fail-closed configuration for the managed reviewer server."""

    host: str = "0.0.0.0"
    port: int = DEFAULT_PORT
    enabled: bool = False
    repo_allowlist: frozenset[str] = frozenset()
    allow_all_repos: bool = False
    s2s_secret: str = field(default="", repr=False)
    evidence_secret: str = field(default="", repr=False)
    openai_api_key: str = field(default="", repr=False)
    anthropic_api_key: str = field(default="", repr=False)
    openai_model: str = "gpt-5.4"
    anthropic_model: str = "claude-sonnet-4-6"
    github_app_id: str = ""
    github_app_private_key: str = field(default="", repr=False)
    github_api_base: str = "https://api.github.com"

    def __post_init__(self) -> None:
        if not self.host or any(c.isspace() or ord(c) < 32 for c in self.host) or not is_strict_int(self.port) or not (1 <= self.port <= 65535):
            raise ValueError("invalid host or port")
        if not is_https_url(self.github_api_base) or not self.openai_model.strip() or not self.anthropic_model.strip():
            raise ValueError("invalid github_api_base or model configuration")

    @property
    def available_providers(self) -> tuple[str, ...]:
        return tuple(p for p, k in (("openai", self.openai_api_key), ("anthropic", self.anthropic_api_key)) if k)

    def is_repo_allowed(self, repo_full_name: str) -> bool:
        slug = repo_full_name.strip().lower()
        return _is_valid_repo_slug(slug) and (self.allow_all_repos or slug in self.repo_allowlist)

    def is_ready_to_serve(self, *, has_token_provider: bool = False) -> bool:
        if not self.enabled:
            return True
        has_gh = has_token_provider or bool(self.github_app_id and self.github_app_private_key)
        return bool(self.s2s_secret and self.evidence_secret and self.available_providers and has_gh and (self.allow_all_repos or self.repo_allowlist))

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ManagedReviewerConfig:
        src = os.environ if env is None else env
        def g(key: str, default: str = "") -> str:
            return src.get(key, "").strip() or default
        raw_allow, raw_pem = g("CODE_MOWER_MANAGED_REVIEWER_REPO_ALLOWLIST"), g("CODE_MOWER_REVIEWER_APP_PRIVATE_KEY")
        if not raw_allow or raw_allow == "*":
            allowlist, allow_all = frozenset(), raw_allow == "*"
        else:
            repos = {item for p in raw_allow.split(",") if (item := p.strip().lower())}
            if any(not _is_valid_repo_slug(r) for r in repos):
                raise ValueError("invalid repository allowlist entry")
            allowlist, allow_all = frozenset(repos), False
        pem = raw_pem.replace("\\n", "\n") if ("\\n" in raw_pem and "\n" not in raw_pem) else raw_pem
        return cls(
            host=g("CODE_MOWER_MANAGED_REVIEWER_HOST", "0.0.0.0"), port=parse_port(src.get("PORT")),
            enabled=g("CODE_MOWER_MANAGED_REVIEWER_ENABLED", "0").lower() in {"1", "true"},
            repo_allowlist=allowlist, allow_all_repos=allow_all,
            s2s_secret=g("CODE_MOWER_MANAGED_REVIEWER_S2S_SECRET"), evidence_secret=g("CODE_MOWER_REVIEWER_EVIDENCE_SECRET"),
            openai_api_key=g("OPENAI_API_KEY"), anthropic_api_key=g("ANTHROPIC_API_KEY"),
            openai_model=g("CODE_MOWER_MANAGED_REVIEWER_OPENAI_MODEL", "gpt-5.4"),
            anthropic_model=g("CODE_MOWER_MANAGED_REVIEWER_ANTHROPIC_MODEL", "claude-sonnet-4-6"),
            github_app_id=g("CODE_MOWER_REVIEWER_APP_ID"), github_app_private_key=pem,
            github_api_base=g("CODE_MOWER_REVIEWER_GITHUB_API_BASE", "https://api.github.com"),
        )


def sign_s2s_request(secret: str | bytes, timestamp: int | str, raw_body: bytes) -> str:
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    ts_str = str(timestamp).strip()
    if not secret_bytes or not ts_str or len(ts_str) > 18 or not ts_str.isascii() or not ts_str.isdigit():
        raise ValueError("secret and non-negative integer timestamp are required")
    return f"sha256={hmac.new(secret_bytes, f'{ts_str}.'.encode('ascii') + raw_body, hashlib.sha256).hexdigest()}"


def verify_s2s_request(*, secret: str, timestamp_header: str | None, signature_header: str | None, raw_body: bytes, now: int | None = None) -> tuple[bool, int | None, str | None]:
    if not secret or not timestamp_header or not signature_header:
        return False, None, None
    ts_str, sig = timestamp_header.strip(), signature_header.strip()
    if not ts_str or len(ts_str) > 18 or not ts_str.isascii() or not ts_str.isdigit() or not sig.startswith("sha256=") or not _SHA256_RE.fullmatch(sig[7:]):
        return False, None, None
    ts_val, current = int(ts_str), int(time.time()) if now is None else int(now)
    if current - ts_val > S2S_MAX_AGE_SECONDS or ts_val - current > S2S_MAX_FUTURE_SKEW_SECONDS or not hmac.compare_digest(sig.encode("ascii"), sign_s2s_request(secret, ts_str, raw_body).encode("ascii")):
        return False, None, None
    return True, ts_val, sig[7:]


def _mint_scoped_read_token(
    *, app_id: str, private_key_pem: str, installation_id: int, repository_id: int, repo_full_name: str,
    required_permission: str, allowed_permissions: frozenset[tuple[str, str]],
    api_base: str = "https://api.github.com", transport: HttpTransport = default_http_transport,
    timeout: float = 15.0, clock: Callable[[], float] = time.time,
) -> str:
    """Mint an ephemeral read-only GitHub App installation token scoped strictly to one repo."""
    if required_permission not in {"pull_requests", "contents"} or not (app_id and private_key_pem and is_strict_int(installation_id) and installation_id > 0 and is_strict_int(repository_id) and repository_id > 0 and is_https_url(api_base)):
        raise ValueError("invalid_token_request")
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {mint_app_jwt(app_id, private_key_pem, timeout_seconds=timeout)}", "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28", "Cache-Control": "no-store"}
    body = json.dumps({"repository_ids": [repository_id], "permissions": {required_permission: "read"}}, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    resp = transport("POST", f"{api_base.rstrip('/')}/app/installations/{installation_id}/access_tokens", headers, body, timeout)
    payload = strict_json_loads(resp.body.decode("utf-8")) if resp.status_code in {200, 201} else None
    if not isinstance(payload, Mapping):
        raise RuntimeError("github_token_exchange_failed")
    token, perms, repos, raw_exp = payload.get("token"), payload.get("permissions"), payload.get("repositories"), payload.get("expires_at")
    if not isinstance(token, str) or not token or any(ord(c) <= 32 or ord(c) >= 127 for c in token) or not isinstance(raw_exp, str) or not raw_exp.strip():
        raise RuntimeError("github_token_invalid_payload")
    exp_dt = datetime.fromisoformat(raw_exp.strip().replace("Z", "+00:00"))
    if exp_dt.tzinfo is None or exp_dt.astimezone(timezone.utc).timestamp() <= clock():
        raise RuntimeError("github_token_expired")
    if not isinstance(perms, Mapping) or not perms or any(not isinstance(k, str) or not isinstance(v, str) for k, v in perms.items()):
        raise RuntimeError("github_token_permissions_invalid")
    granted = {(k.strip().lower(), v.strip().lower()) for k, v in perms.items()}
    repo_ok = payload.get("repository_selection") == "selected" and isinstance(repos, list) and len(repos) == 1 and isinstance(repos[0], Mapping) and is_strict_int(repos[0].get("id")) and repos[0]["id"] == repository_id and isinstance(repos[0].get("full_name"), str) and repos[0]["full_name"].strip().lower() == repo_full_name.strip().lower()
    if (required_permission, "read") not in granted or not granted.issubset(allowed_permissions) or not repo_ok:
        raise RuntimeError("github_token_scope_invalid")
    return token


def mint_scoped_pr_read_token(
    *, app_id: str, private_key_pem: str, installation_id: int, repository_id: int, repo_full_name: str,
    api_base: str = "https://api.github.com", transport: HttpTransport = default_http_transport,
    timeout: float = 15.0, clock: Callable[[], float] = time.time,
) -> str:
    """Mint an ephemeral GitHub App installation token scoped strictly to one repo's PR read."""
    return _mint_scoped_read_token(app_id=app_id, private_key_pem=private_key_pem, installation_id=installation_id, repository_id=repository_id, repo_full_name=repo_full_name, required_permission="pull_requests", allowed_permissions=_ALLOWED_TOKEN_PERMS, api_base=api_base, transport=transport, timeout=timeout, clock=clock)


def mint_scoped_replay_read_token(
    *, app_id: str, private_key_pem: str, installation_id: int, repository_id: int, repo_full_name: str,
    api_base: str = "https://api.github.com", transport: HttpTransport = default_http_transport,
    timeout: float = 15.0, clock: Callable[[], float] = time.time,
) -> str:
    """Mint an ephemeral read-only GitHub App installation token scoped strictly to one repo's compare read."""
    return _mint_scoped_read_token(app_id=app_id, private_key_pem=private_key_pem, installation_id=installation_id, repository_id=repository_id, repo_full_name=repo_full_name, required_permission="contents", allowed_permissions=_ALLOWED_REPLAY_TOKEN_PERMS, api_base=api_base, transport=transport, timeout=timeout, clock=clock)


def _validate_review_request(p: Any) -> dict[str, Any] | None:
    if not isinstance(p, Mapping) or set(p.keys()) != _REQUIRED_REVIEW_KEYS:
        return None
    bv = p["builder_vendors"]
    bv_ok = bv is None or isinstance(bv, str) or (isinstance(bv, list) and len(bv) <= 64 and all(isinstance(v, str) for v in bv))
    valid = (
        isinstance(p["tenant_id"], str) and bool(p["tenant_id"].strip()) and isinstance(p["repo_full_name"], str) and _is_valid_repo_slug(p["repo_full_name"])
        and all(is_strict_int(p[k]) and p[k] > 0 for k in ("installation_id", "repository_id", "pr_number"))
        and isinstance(p["head_sha"], str) and bool(_SHA_RE.fullmatch(p["head_sha"]))
        and isinstance(p["evaluation_kind"], str) and p["evaluation_kind"] in _LIVE_EVALUATION_KINDS and bv_ok
    )
    return {**p, "tenant_id": p["tenant_id"].strip()} if valid else None


def _validate_replay_request(p: Any) -> dict[str, Any] | None:
    if not isinstance(p, Mapping) or set(p.keys()) != _REQUIRED_REPLAY_KEYS:
        return None
    bv = p["builder_vendors"]
    bv_ok = bv is None or isinstance(bv, str) or (isinstance(bv, list) and len(bv) <= 64 and all(isinstance(v, str) for v in bv))
    valid = (
        isinstance(p["tenant_id"], str) and bool(p["tenant_id"].strip())
        and isinstance(p["replay_run_id"], str) and bool(_UUID_RE.fullmatch(p["replay_run_id"]))
        and isinstance(p["repo_full_name"], str) and _is_valid_repo_slug(p["repo_full_name"])
        and all(is_strict_int(p[k]) and p[k] > 0 for k in ("installation_id", "repository_id", "pr_number"))
        and isinstance(p["base_sha"], str) and bool(_FULL_SHA_RE.fullmatch(p["base_sha"]))
        and isinstance(p["head_sha"], str) and bool(_FULL_SHA_RE.fullmatch(p["head_sha"]))
        and isinstance(p["evaluation_kind"], str) and p["evaluation_kind"] == "historical_replay" and bv_ok
    )
    return {**p, "tenant_id": p["tenant_id"].strip()} if valid else None


class ManagedReviewerHTTPServer(ThreadingHTTPServer):
    """Single-review-concurrency HTTP server with non-blocking health probes."""

    allow_reuse_address, daemon_threads = True, True

    def __init__(self, config: ManagedReviewerConfig, *, token_provider: TokenProvider | None = None, replay_token_provider: TokenProvider | None = None, github_transport: HttpTransport = default_http_transport, llm_transport: HttpTransport = default_http_transport, clock: Callable[[], float] = time.time, bind_port: int | None = None) -> None:
        self.config, self._token_provider, self._replay_token_provider, self._github_transport, self._llm_transport, self._clock = config, token_provider, replay_token_provider, github_transport, llm_transport, clock
        self._review_lock, self._replay_lock, self._seen_s2s = threading.Lock(), threading.Lock(), {}
        super().__init__((config.host, config.port if bind_port is None else bind_port), _ManagedReviewerHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        _LOG.warning("managed_reviewer_http_error")

    def claim_s2s_nonce(self, sig_hex: str, ts_val: int, now: int) -> bool:
        cutoff = now - S2S_MAX_AGE_SECONDS - S2S_MAX_FUTURE_SKEW_SECONDS
        with self._replay_lock:
            self._seen_s2s = {k: v for k, v in self._seen_s2s.items() if v >= cutoff}
            if sig_hex in self._seen_s2s or len(self._seen_s2s) >= MAX_REPLAY_CACHE_ENTRIES:
                return False
            self._seen_s2s[sig_hex] = ts_val
            return True

    def handle_review_task(self, req: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        if not self.config.is_repo_allowed(req["repo_full_name"]):
            return 403, {"ok": False, "error": "repository_not_allowlisted"}
        selection = select_managed_lanes(builder_vendors=req["builder_vendors"], evaluation_kind=req["evaluation_kind"], available_providers=self.config.available_providers)
        if selection.status != "ok":
            return 200, {"ok": False, "status": "blocked", "reason": selection.reason, "envelopes": []}
        if self._token_provider is None and (not self.config.github_app_id or not self.config.github_app_private_key):
            return 503, {"ok": False, "error": "github_app_unconfigured"}
        try:
            gh_token = self._token_provider(req["installation_id"], req["repository_id"], req["repo_full_name"]) if self._token_provider is not None else mint_scoped_pr_read_token(
                app_id=self.config.github_app_id, private_key_pem=self.config.github_app_private_key,
                installation_id=req["installation_id"], repository_id=req["repository_id"],
                repo_full_name=req["repo_full_name"], api_base=self.config.github_api_base, transport=self._github_transport, clock=self._clock,
            )
            if not isinstance(gh_token, str) or not gh_token.strip():
                raise RuntimeError("github_token_missing")
        except (GitHubAppAuthError, URLError, HTTPException, OSError, RuntimeError, ValueError):
            return 200, {"ok": True, "status": "incomplete", "reason": "github_token_unavailable", "envelopes": []}

        owner, repo = req["repo_full_name"].split("/", 1)
        pr_url, repo_mismatch = f"{self.config.github_api_base.rstrip('/')}/repos/{owner}/{repo}/pulls/{req['pr_number']}", False

        def _verified_gh(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
            nonlocal repo_mismatch
            resp = self._github_transport(method, url, headers, body, timeout)
            if url == pr_url and resp.status_code == 200:
                try:
                    meta = strict_json_loads(resp.body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    meta = None
                repo_obj = meta.get("base", {}).get("repo") if isinstance(meta, Mapping) and isinstance(meta.get("base"), Mapping) else None
                m_id, m_name = (repo_obj.get("id"), repo_obj.get("full_name")) if isinstance(repo_obj, Mapping) else (None, None)
                if not (is_strict_int(m_id) and m_id == req["repository_id"] and (m_name is None or (isinstance(m_name, str) and m_name.strip().lower() == req["repo_full_name"].strip().lower()))):
                    repo_mismatch = True
                    return HttpResponse(409, b"{}")
            return resp

        collected = collect_api_pr_diff(owner=owner, repo=repo, pr_number=req["pr_number"], head_sha=req["head_sha"], github_token=gh_token.strip(), api_base=self.config.github_api_base, transport=_verified_gh)
        if repo_mismatch or collected.status != "complete" or collected.diff_identity is None or collected.head_sha != req["head_sha"] or not collected.files:
            reason = "repository_binding_mismatch" if repo_mismatch else ("no_reviewable_files" if collected.status == "complete" and not collected.files else (collected.reason or "diff_unavailable"))
            return 200, {"ok": True, "status": "incomplete", "reason": reason, "envelopes": []}

        all_ok, envelopes = self._run_adapters_and_sign(req, selection, collected)
        return 200, {"ok": all_ok, "status": "ok" if all_ok else "error", "envelopes": envelopes}

    def _run_adapters_and_sign(self, req: Mapping[str, Any], selection: Any, collected: Any) -> tuple[bool, list[dict[str, Any]]]:
        results = [(lane, (OpenAIManagedAdapter(api_key=self.config.openai_api_key, model=self.config.openai_model, transport=self._llm_transport) if lane == "openai" else AnthropicManagedAdapter(api_key=self.config.anthropic_api_key, model=self.config.anthropic_model, transport=self._llm_transport)).review(collected)) for lane in selection.lanes]
        now_ts, envelopes = int(self._clock()), []
        for lane, result in results:
            sign_kw: dict[str, Any] = dict(tenant_id=req["tenant_id"], installation_id=req["installation_id"], repository_id=req["repository_id"], pr_number=req["pr_number"], head_sha=req["head_sha"], diff_identity=collected.diff_identity, lane=lane, evaluation_kind=req["evaluation_kind"], provenance_status=selection.provenance_status, secret=self.config.evidence_secret, now=now_ts, skipped_files=collected.skipped_files, collected_diff=collected)
            if req["evaluation_kind"] == "historical_replay":
                sign_kw.update(replay_run_id=req["replay_run_id"], base_sha=req["base_sha"])
            try:
                envelopes.append(sign_evidence_envelope(result=result, **sign_kw))
            except ValueError:
                envelopes.append(sign_evidence_envelope(result=ManagedReviewResult(lane, "error", reason="envelope_validation_failed", head_sha=req["head_sha"], diff_identity=collected.diff_identity), **sign_kw))
        return all(env["payload"]["status"] == "ok" for env in envelopes), envelopes

    def handle_replay_task(self, req: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        if req.get("evaluation_kind") != "historical_replay":
            return 400, {"ok": False, "error": "invalid_request"}
        if not self.config.is_repo_allowed(req["repo_full_name"]):
            return 403, {"ok": False, "error": "repository_not_allowlisted"}
        meta = {"replay_run_id": req["replay_run_id"], "base_sha": req["base_sha"], "head_sha": req["head_sha"]}
        selection = select_managed_lanes(builder_vendors=req["builder_vendors"], evaluation_kind="historical_replay", available_providers=self.config.available_providers)
        if selection.status != "ok":
            return 200, {"ok": False, "status": "blocked", "reason": selection.reason, **meta, "envelopes": []}
        if self._replay_token_provider is None and (not self.config.github_app_id or not self.config.github_app_private_key):
            return 503, {"ok": False, "error": "github_app_unconfigured"}
        try:
            gh_token = self._replay_token_provider(req["installation_id"], req["repository_id"], req["repo_full_name"]) if self._replay_token_provider is not None else mint_scoped_replay_read_token(
                app_id=self.config.github_app_id, private_key_pem=self.config.github_app_private_key,
                installation_id=req["installation_id"], repository_id=req["repository_id"],
                repo_full_name=req["repo_full_name"], api_base=self.config.github_api_base, transport=self._github_transport, clock=self._clock,
            )
            if not isinstance(gh_token, str) or not gh_token.strip():
                raise RuntimeError("github_token_missing")
        except (GitHubAppAuthError, URLError, HTTPException, OSError, RuntimeError, ValueError):
            return 200, {"ok": True, "status": "incomplete", "reason": "github_token_unavailable", **meta, "envelopes": []}

        owner, repo = req["repo_full_name"].split("/", 1)

        def _readonly_gh(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
            if method.upper() != "GET" or body is not None:
                raise ValueError("replay_write_forbidden")
            return self._github_transport(method, url, headers, body, timeout)

        collected = collect_api_compare_diff(owner=owner, repo=repo, pr_number=req["pr_number"], base_sha=req["base_sha"], head_sha=req["head_sha"], github_token=gh_token.strip(), api_base=self.config.github_api_base, transport=_readonly_gh)
        if collected.status != "complete" or collected.diff_identity is None or collected.head_sha != req["head_sha"] or not collected.files:
            reason = "no_reviewable_files" if collected.status == "complete" and not collected.files else (collected.reason or "diff_unavailable")
            return 200, {"ok": True, "status": "incomplete", "reason": reason, **meta, "envelopes": []}
        all_ok, envelopes = self._run_adapters_and_sign(req, selection, collected)
        return 200, {"ok": all_ok, "status": "ok" if all_ok else "error", **meta, "envelopes": envelopes}


class _ManagedReviewerHandler(BaseHTTPRequestHandler):
    server: ManagedReviewerHTTPServer
    server_version, sys_version = "managed-reviewer", ""

    def setup(self) -> None:
        super().setup()
        self.request.settimeout(REQUEST_TIMEOUT_SECONDS)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._send_json(code, {"ok": False, "error": "http_error"})

    def _send_json(self, status: int, payload: Mapping[str, Any], *, extra: Mapping[str, str] | None = None) -> None:
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        self.send_response(status)
        for k, v in (("Content-Type", "application/json"), ("Content-Length", str(len(raw))), ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"), *(extra or {}).items()):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _single_header(self, name: str) -> tuple[bool, str | None]:
        vals = self.headers.get_all(name)
        return (True, None) if not vals else ((True, vals[0]) if len(vals) == 1 else (False, None))

    def do_GET(self) -> None:  # noqa: N802
        cfg = self.server.config
        if self.path == "/livez":
            return self._send_json(200, {"ok": True, "service": "managed-reviewer"})
        if self.path == "/readyz":
            ready = cfg.is_ready_to_serve(has_token_provider=self.server._token_provider is not None)
            return self._send_json(200 if ready else 503, {"ok": ready, "enabled": cfg.enabled, "providers": list(cfg.available_providers), "allowlist_count": len(cfg.repo_allowlist)})
        is_rev = self.path in _POST_TASK_PATHS
        self._send_json(405 if is_rev else 404, {"ok": False, "error": "method_not_allowed" if is_rev else "not_found"}, extra={"Allow": "POST"} if is_rev else None)

    def do_POST(self) -> None:  # noqa: N802
        if self.path not in _POST_TASK_PATHS:
            is_h = self.path in {"/livez", "/readyz"}
            return self._send_json(405 if is_h else 404, {"ok": False, "error": "method_not_allowed" if is_h else "not_found"}, extra={"Allow": "GET"} if is_h else None)
        try:
            self._handle_post_review(is_replay=self.path == "/tasks/evaluate-replay")
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            _LOG.warning("managed_reviewer_internal_error")
            self._send_json(500, {"ok": False, "error": "internal_error"})

    def _handle_post_review(self, *, is_replay: bool = False) -> None:
        ok_cl, raw_len = self._single_header("Content-Length")
        if self.headers.get_all("Transfer-Encoding") or (raw_len is None and not ok_cl):
            return self._send_json(400, {"ok": False, "error": "invalid_request_framing"})
        if raw_len is None:
            return self._send_json(411, {"ok": False, "error": "length_required"})
        t = raw_len.strip()
        if not t or len(t) > 10 or not t.isascii() or not t.isdigit():
            return self._send_json(400, {"ok": False, "error": "invalid_content_length"})
        if (n := int(t)) == 0 or n > MAX_REQUEST_BYTES:
            return self._send_json(400 if n == 0 else 413, {"ok": False, "error": "empty_request_body" if n == 0 else "payload_too_large"})
        if len(raw_body := self.rfile.read(n)) != n:
            return self._send_json(400, {"ok": False, "error": "incomplete_request_body"})
        cfg, now_ts = self.server.config, int(self.server._clock())
        if not cfg.s2s_secret:
            return self._send_json(503, {"ok": False, "error": "s2s_secret_unconfigured"})
        ok_ts, ts_hdr = self._single_header(HEADER_TIMESTAMP)
        ok_sig, sig_hdr = self._single_header(HEADER_SIGNATURE)
        ok_auth, ts_val, sig_hex = verify_s2s_request(secret=cfg.s2s_secret, timestamp_header=ts_hdr, signature_header=sig_hdr, raw_body=raw_body, now=now_ts) if (ok_ts and ok_sig) else (False, None, None)
        if not ok_auth or ts_val is None or sig_hex is None:
            return self._send_json(401, {"ok": False, "error": "unauthorized"})
        if not cfg.enabled or not cfg.evidence_secret:
            return self._send_json(503, {"ok": False, "error": "managed_reviewer_disabled" if not cfg.enabled else "evidence_secret_unconfigured"})
        try:
            validated = (_validate_replay_request if is_replay else _validate_review_request)(strict_json_loads(raw_body.decode("utf-8")))
        except (UnicodeDecodeError, ValueError):
            return self._send_json(400, {"ok": False, "error": "invalid_json"})
        if validated is None:
            return self._send_json(400, {"ok": False, "error": "invalid_request"})
        if not self.server._review_lock.acquire(blocking=False):
            return self._send_json(503, {"ok": False, "error": "busy"}, extra={"Retry-After": "5"})
        try:
            if not self.server.claim_s2s_nonce(sig_hex, ts_val, now_ts):
                return self._send_json(401, {"ok": False, "error": "replay_detected"})
            status, body = self.server.handle_replay_task(validated) if is_replay else self.server.handle_review_task(validated)
        finally:
            self.server._review_lock.release()
        self._send_json(status, body)


create_server = ManagedReviewerHTTPServer


def run_server(config: ManagedReviewerConfig | None = None) -> int:
    server = create_server(config or ManagedReviewerConfig.from_env())
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda _s, _f: threading.Thread(target=server.shutdown, daemon=True).start())
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0
