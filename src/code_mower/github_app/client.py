"""Metadata-only GitHub REST client for the DB-free GitHub App service.

Key ADR #1146 / #1101 invariants enforced at the HTTP boundary:
- Never requests diff, patch, or raw media types.
- Strips ``patch`` and ``diff_hunk`` fields immediately on JSON decode before
  any caller receives the payload.
- Enforces the explicit repository allowlist before every repo-scoped call.
- Supports ``If-None-Match`` / ``304 Not Modified`` conditional GETs and
  rate-limit header backoff (``X-RateLimit-Remaining`` / ``Retry-After``).
- Distinguishes rate-limit 403/429 responses from revocation/auth 401/403
  failures and immediately halts mutations via ``InstallationTokenProvider``.
- Publishes ``code-mower/gate`` commit status idempotently (skipping redundant
  writes when ``head_sha`` already carries the matching status).
"""

from __future__ import annotations

import base64
import email.utils
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, quote, unquote

from .. import p2_cap, p2_graduation
from ..audit_publication import FINDING_ID_RE
from .auth import (
    GITHUB_API_VERSION,
    GitHubAppAuthError,
    GitHubAppRateLimitError,
    HttpTransport,
    InstallationRevokedError,
    InstallationToken,
    InstallationTokenProvider,
    RawHttpResponse,
    RepositoryAllowlist,
    RepositoryNotAllowedError,
    _open_no_redirect,
)
from .profiles import (
    ALLOWED_GATE_STATUS_CONTEXTS,
    GATE_STATUS_CONTEXT,
    PermissionProfile,
    PermissionProfileError,
    assert_managed_pr_ops_label,
    validate_shadow_status_context,
)
from .steward import STEWARD_CI_COMMENT_MARKER

MAX_API_RESPONSE_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_ETAG_ENTRIES = 4096
DEFAULT_MAX_BACKOFF_EVENTS = 256
DEFAULT_MAX_RATE_LIMIT_RETRIES = 3
DEFAULT_MAX_BACKOFF_SECONDS = 60.0
MIN_SECONDARY_RATE_LIMIT_SECONDS = 60.0

# Fields stripped immediately at the HTTP client boundary per ADR #1146 Section 2.2.1.
STRIPPED_RESPONSE_FIELDS: frozenset[str] = frozenset({"patch", "diff_hunk"})
DISALLOWED_ACCEPT_TOKENS: tuple[str, ...] = (
    "vnd.github.diff",
    "vnd.github.patch",
    "vnd.github.raw",
)
VALID_COMMIT_STATUS_STATES: frozenset[str] = frozenset(
    {"error", "failure", "pending", "success"}
)
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_COMPARE_SHA_PAIR_RE, _SAFE_DEFAULT_BRANCH_RE = re.compile(r"^[0-9a-fA-F]{40}\.\.\.[0-9a-fA-F]{40}$"), re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
MAX_SINGLE_FILE_CONFIG_BYTES, _COMPARE_FILES_TRUNCATION_LIMIT = 128 * 1024, 300
ALLOWED_POLICY_CONTENT_PATHS: tuple[str, ...] = (".code-mower/policy.yml", "code-mower.yml")
_ALLOWED_POLICY_SUBPATHS: frozenset[tuple[str, ...]] = frozenset(
    {("contents", ".code-mower", "policy.yml"), ("contents", "code-mower.yml")}
)

def _is_safe_default_branch_ref(ref: str) -> bool:
    c = str(ref or "").strip()
    return bool(c) and c == ref and not _SHA40_RE.fullmatch(c) and _SAFE_DEFAULT_BRANCH_RE.fullmatch(c) is not None and ".." not in c and "//" not in c and not c.startswith("/") and not c.endswith(("/", ".lock")) and not c.lower().startswith(("refs/pull/", "pull/"))
_LINK_NEXT_RE = re.compile(r';\s*rel="next"', re.IGNORECASE)
_ENCODED_TRAVERSAL_RE = re.compile(r"%(?:2e|2f|5c)", re.IGNORECASE)
_FORBIDDEN_CONTENT_RESOURCES = frozenset({"contents", "tarball", "zipball"})
_ALLOWED_GET_RESOURCE_ROOTS = frozenset({"pulls", "issues", "commits", "actions", "compare", "contents"})
_MAX_DESCRIPTION_CHARS = 140


class GitHubAPIError(RuntimeError):
    """Raised on non-auth, non-recoverable GitHub REST API failures."""

    def __init__(self, method: str, path: str, status: int, message: str = "") -> None:
        self.method = method
        self.path = path
        self.status = status
        detail = f": {message}" if message else ""
        super().__init__(f"GitHub API {method} {path} failed with HTTP {status}{detail}")


class RateLimitExceededError(GitHubAPIError):
    """Raised when GitHub rate limits persist after bounded retries."""

    def __init__(
        self,
        method: str,
        path: str,
        status: int,
        retry_after_seconds: float,
    ) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            method,
            path,
            status,
            f"rate limit exhausted (retry_after={retry_after_seconds:.1f}s)",
        )


def strip_disallowed_fields(payload: Any) -> Any:
    """Recursively remove diff/patch fields immediately at the HTTP client boundary."""

    if isinstance(payload, dict):
        return {
            key: strip_disallowed_fields(value)
            for key, value in payload.items()
            if key not in STRIPPED_RESPONSE_FIELDS
        }
    if isinstance(payload, list):
        return [strip_disallowed_fields(item) for item in payload]
    return payload


@dataclass(frozen=True)
class RateLimitInfo:
    """Parsed GitHub rate-limit response headers."""

    limit: int | None = None
    remaining: int | None = None
    reset_at: int | None = None
    retry_after_seconds: float | None = None


def parse_rate_limit_headers(
    headers: Mapping[str, str],
    *,
    now: float,
) -> RateLimitInfo:
    """Extract normalized rate-limit metadata from lowercase HTTP headers."""

    lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}

    def _int_or_none(key: str) -> int | None:
        raw = lowered.get(key)
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    retry_after: float | None = None
    raw_retry = lowered.get("retry-after")
    if raw_retry:
        try:
            retry_after = max(0.0, float(raw_retry))
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(raw_retry)
                retry_after = max(0.0, dt.timestamp() - now)
            except (TypeError, ValueError):
                retry_after = None

    return RateLimitInfo(
        limit=_int_or_none("x-ratelimit-limit"),
        remaining=_int_or_none("x-ratelimit-remaining"),
        reset_at=_int_or_none("x-ratelimit-reset"),
        retry_after_seconds=retry_after,
    )


def is_rate_limit_response(
    status: int,
    rate_limit: RateLimitInfo,
    body: bytes,
) -> bool:
    """Return True when a 403/429 response represents rate limiting rather than revocation."""

    if status == 429:
        return True
    if status != 403:
        return False
    if rate_limit.retry_after_seconds is not None:
        return True
    if rate_limit.remaining == 0:
        return True
    lowered_body = body[:1024].decode("utf-8", errors="ignore").lower()
    return "rate limit" in lowered_body or "secondary rate limit" in lowered_body


def is_secondary_rate_limit_response(
    status: int,
    rate_limit: RateLimitInfo,
    body: bytes,
) -> bool:
    """Return True when a 403/429 without Retry-After indicates a secondary/abuse rate limit."""

    if status not in {403, 429}:
        return False
    if rate_limit.retry_after_seconds is not None:
        return False
    if rate_limit.remaining == 0:
        return False
    if status == 429:
        return True
    lowered_body = body[:1024].decode("utf-8", errors="ignore").lower()
    return (
        "secondary rate limit" in lowered_body
        or "abuse" in lowered_body
        or "rate limit" in lowered_body
    )


def required_rate_limit_wait_seconds(
    rate_limit: RateLimitInfo,
    *,
    now: float,
    secondary: bool = False,
    attempt: int = 0,
) -> float | None:
    """Return the server-mandated wait from Retry-After, X-RateLimit-Reset, or secondary cooldown."""

    if rate_limit.retry_after_seconds is not None:
        return max(0.0, float(rate_limit.retry_after_seconds))
    if rate_limit.remaining == 0 and rate_limit.reset_at is not None:
        return max(1.0, float(rate_limit.reset_at) - now)
    if secondary:
        return MIN_SECONDARY_RATE_LIMIT_SECONDS * float(2 ** max(0, attempt))
    return None


def compute_backoff_seconds(
    rate_limit: RateLimitInfo,
    *,
    now: float,
    attempt: int,
    max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS,
    secondary: bool = False,
) -> float:
    """Compute bounded retry backoff from Retry-After, X-RateLimit-Reset, or exponential fallback."""

    required = required_rate_limit_wait_seconds(
        rate_limit,
        now=now,
        secondary=secondary,
        attempt=attempt,
    )
    delay = required if required is not None else float(2**attempt)
    return max(0.0, min(delay, max_backoff_seconds))


@dataclass(frozen=True)
class GitHubAPIResponse:
    """Structured metadata-only GitHub REST API response."""

    status: int
    payload: Any
    not_modified: bool
    etag: str | None
    rate_limit: RateLimitInfo
    has_next_page: bool = False
    has_link_header: bool = False


@dataclass(frozen=True)
class StatusPublishResult:
    """Outcome of idempotent commit-status publication."""

    repo: str
    head_sha: str
    context: str
    state: str
    description: str
    action: str  # "published" | "skipped_unchanged"
    target_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "head_sha": self.head_sha,
            "context": self.context,
            "state": self.state,
            "description": self.description,
            "action": self.action,
            "target_url": self.target_url,
        }


def _default_api_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
) -> RawHttpResponse:
    request = urllib.request.Request(
        url,
        data=body,
        headers=dict(headers),
        method=method,
    )
    try:
        with _open_no_redirect(request, timeout=timeout) as response:
            raw = response.read(MAX_API_RESPONSE_BYTES + 1)
            if len(raw) > MAX_API_RESPONSE_BYTES:
                raise GitHubAPIError(method, url, 502, "response exceeded byte limit")
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            return RawHttpResponse(status=int(response.status), headers=resp_headers, body=raw)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(MAX_API_RESPONSE_BYTES)
            resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            return RawHttpResponse(status=int(exc.code), headers=resp_headers, body=raw)
        except (TimeoutError, OSError, http.client.HTTPException) as read_exc:
            raise GitHubAPIError(
                method, url, 504, f"transport read error: {type(read_exc).__name__}"
            ) from read_exc
        finally:
            exc.close()
    except urllib.error.URLError as exc:
        raise GitHubAPIError(method, url, 503, f"transport error: {exc.reason}") from exc
    except (TimeoutError, OSError, http.client.HTTPException) as exc:
        raise GitHubAPIError(
            method, url, 504, f"transport error: {type(exc).__name__}"
        ) from exc


def _positive_id(value: int) -> int:
    if type(value) is not int or value <= 0:
        raise PermissionProfileError("expected a positive integer ID")
    return value

_FORBIDDEN_DIRECTIVE_LINE_RE = re.compile(r"(?i)\s*CODE_MOWER_(?:DECISION|AUDIT_VERDICT|BUILDER)\b")
def _strict_json_object(raw: str) -> dict[str, Any] | None:
    try: parsed = json.loads(raw, object_pairs_hook=lambda pairs: (_ for _ in ()).throw(ValueError()) if len({k for k, _ in pairs}) != len(pairs) else dict(pairs))  # noqa: E701
    except (ValueError, TypeError): return None  # noqa: E701
    return parsed if isinstance(parsed, dict) else None
def _is_valid_finding_id_list(value: Any) -> bool:
    return isinstance(value, list) and len(value) <= 1000 and all(isinstance(x, str) and FINDING_ID_RE.fullmatch(x) is not None for x in value)
def _is_valid_p2_graduation_payload(pl: dict[str, Any] | None, *, expected_pr_number: int | None) -> bool:
    req = {"counted_rounds", "followup_issue", "head_sha", "limit", "pr_number", "remaining_finding_ids"}
    if pl is None or not req.issubset(pl) or not (set(pl) <= (req | {"base_ref", "base_sha"})): return False  # noqa: E701
    ref = pl["followup_issue"]
    return isinstance(pl["head_sha"], str) and _SHA40_RE.fullmatch(pl["head_sha"]) is not None and type(pl["counted_rounds"]) is int and pl["counted_rounds"] >= 1 and type(pl["limit"]) is int and pl["limit"] >= 1 and type(pl["pr_number"]) is int and pl["pr_number"] >= 1 and (expected_pr_number is None or pl["pr_number"] == expected_pr_number) and ((type(ref) is int and ref >= 1) or (isinstance(ref, str) and p2_cap._SAFE_ISSUE_REF_RE.fullmatch(ref.strip()) is not None)) and _is_valid_finding_id_list(pl["remaining_finding_ids"]) and ("base_ref" not in pl or (isinstance(pl["base_ref"], str) and 0 < len(pl["base_ref"]) <= 200 and pl["base_ref"] == pl["base_ref"].strip() and not any(ord(ch) < 32 or ord(ch) == 127 for ch in pl["base_ref"]))) and ("base_sha" not in pl or (isinstance(pl["base_sha"], str) and _SHA40_RE.fullmatch(pl["base_sha"]) is not None))
def _is_valid_p2_followup_issue(title: str, text: str, extra: Mapping[str, Any]) -> bool:
    if not (set(extra) <= {"labels"}) or ("labels" in extra and not (isinstance(extra["labels"], (list, tuple)) and len(extra["labels"]) <= 1 and all(lbl == p2_cap.P2_FOLLOWUP_LABEL for lbl in extra["labels"]))) or not (0 < len(title) <= 256 and title == title.strip() and not any(ord(ch) < 32 or ord(ch) == 127 for ch in title) and title.startswith("Code Mower P2 follow-up")) or not (0 < len(text) <= 16_384) or any(_FORBIDDEN_DIRECTIVE_LINE_RE.match(line) for line in text.splitlines()) or text.count("<!--") != 1 or text.count("-->") != 1:
        return False
    comments, prefix = re.findall(r"<!--.*?-->", text, re.S), f"{p2_graduation.P2_FOLLOWUP_ENTRY_MARKER_PREFIX} "
    if len(comments) != 1 or not (comments[0].startswith(prefix) and comments[0].endswith(" -->")): return False  # noqa: E701
    pl = _strict_json_object(comments[0][len(prefix) : -4])
    return pl is not None and set(pl) == {"head_sha", "pr_number", "remaining_finding_ids"} and isinstance(pl["head_sha"], str) and _SHA40_RE.fullmatch(pl["head_sha"]) is not None and type(pl["pr_number"]) is int and pl["pr_number"] >= 1 and _is_valid_finding_id_list(pl["remaining_finding_ids"])


_BLOCKED_FINDINGS_MARKER_RE = re.compile(r"<!-- CODE_MOWER_BLOCKED_FINDINGS:[a-z0-9][a-z0-9_-]{0,31} -->")

def _blocked_findings_marker_from_body(text: object) -> str | None:
    if not isinstance(text, str) or text.count("<!--") != 1 or text.count("-->") != 1:
        return None
    comments = re.findall(r"<!--.*?-->", text, re.S)
    return comments[0] if len(comments) == 1 and _BLOCKED_FINDINGS_MARKER_RE.fullmatch(comments[0]) else None

def _rolling_comment_marker_from_body(text: object) -> str | None:
    if (bf := _blocked_findings_marker_from_body(text)) is not None:
        return bf
    if isinstance(text, str) and text.count("<!--") == 1 and text.count("-->") == 1 and re.findall(r"<!--.*?-->", text, re.S) == [STEWARD_CI_COMMENT_MARKER]:
        return STEWARD_CI_COMMENT_MARKER
    return None

def _comment_mutation(text: object, *, issue_number: int | None = None) -> str:
    if not isinstance(text, str) or not 0 < len(text) <= 16_384:
        raise PermissionProfileError("invalid managed comment length or type")
    if any(_FORBIDDEN_DIRECTIVE_LINE_RE.match(line) for line in text.splitlines()):
        raise PermissionProfileError("forbidden directive in managed comment")
    count = text.count("<!--")
    comments = re.findall(r"<!--.*?-->", text, re.S) if count in (1, 2) else []
    if not comments or len(comments) != count or text.count("-->") != count:
        raise PermissionProfileError("invalid managed comment markers")
    sha, token = r"[0-9a-fA-F]{40}", r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
    checkin = rf"<!-- (?P<tag>CODE_MOWER_P2_(?:OWNER_)?CHECKIN): head_sha=(?P<sha>{sha}) -->"
    scope = r"<!-- (?P=tag)_SCOPE: head_sha=(?i:(?P=sha)) bc=[0-9]+ scope=[0-9a-fA-F]{16} -->"
    if re.fullmatch(checkin + (scope if count == 2 else ""), "".join(comments)):
        return "post_p2_checkin_comment"
    if count == 1 and re.fullmatch(rf"<!-- CODE_MOWER_OWNER_NOTIFY:[A-Za-z0-9._:/-]{{1,64}}:(?:{sha}|issue-[1-9][0-9]*) -->", comments[0]):
        return "post_owner_notify_comment"
    if count == 1 and re.fullmatch(rf"<!-- CODE_MOWER_FIX_ROUND:{sha}:{token}:{token} -->", comments[0]):
        return "post_fix_round_comment"
    grad_prefix = f"{p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX} "
    if count == 1 and comments[0].startswith(grad_prefix) and comments[0].endswith(" -->"):
        pl = _strict_json_object(comments[0][len(grad_prefix) : -4])
        if _is_valid_p2_graduation_payload(pl, expected_pr_number=issue_number):
            return "post_p2_graduation_comment"
    if count == 1 and _BLOCKED_FINDINGS_MARKER_RE.fullmatch(comments[0]):
        return "publish_audit_check_run"
    if count == 1 and comments[0] == STEWARD_CI_COMMENT_MARKER:
        return "post_steward_ci_comment"
    raise PermissionProfileError("expected one managed comment family")

def _pr_ops_mutation(method: str, parts: list[str], body: Mapping[str, Any] | None, checks_write: bool) -> str:
    if len(parts) > 1 and not (method == "PATCH" and parts[0] == "issues" and parts[1] == "comments") and not re.fullmatch(r"[1-9][0-9]*", parts[1]):
        raise PermissionProfileError("invalid issue number")
    match method, parts, body:
        case "POST", ["issues"], {"title": str(title), "body": str(text), **extra}:
            if _is_valid_p2_followup_issue(title, text, extra):
                return "create_p2_followup_issue"
        case "DELETE", ["issues", _, "labels", label], None:
            assert_managed_pr_ops_label(unquote(label))
            return "remove_managed_label"
        case "POST", ["issues", _, "labels"], {"labels": labels, **extra}:
            if not extra and isinstance(labels, (list, tuple)) and 1 <= len(labels) <= 20:
                for label in labels:
                    assert_managed_pr_ops_label(label)
                return "add_managed_label"
        case "POST", ["issues", _, "assignees"], {"assignees": users, **extra}:
            if (not extra and isinstance(users, (list, tuple)) and len(users) == 1 and isinstance(users[0], str)
                    and re.fullmatch(r"(?!-)(?!.*--)[A-Za-z0-9-]{1,39}(?<!-)", users[0])):
                return "assign_owner"
        case "POST", ["issues", num, "comments"], {"body": text, **extra} if not extra:
            op = _comment_mutation(text, issue_number=int(num))
            if op != "publish_audit_check_run" or checks_write is True:
                return op
        case "PATCH", ["issues", "comments", cid], {"body": text, **extra} if not extra and re.fullmatch(r"[1-9][0-9]*", cid):
            op = _comment_mutation(text)
            if op == "post_steward_ci_comment" or (op == "publish_audit_check_run" and checks_write is True):
                return op
        case "POST", ["check-runs"], {"name": str(name), "head_sha": str(sha), **options} if checks_write is True:
            status, conclusion = options.get("status", "queued"), options.get("conclusion")
            output, url = options.get("output", {}), options.get("details_url")
            conclusions = ("success", "failure", "neutral", "cancelled", "timed_out", "action_required", "skipped")
            if (options.keys() <= {"status", "conclusion", "output", "details_url"}
                    and isinstance(output, Mapping) and STRIPPED_RESPONSE_FIELDS.isdisjoint(output)
                    and ("details_url" not in options or (isinstance(url, str) and len(url) <= 512 and re.fullmatch(r"https://\S+", url)))
                    and re.fullmatch(r"code-mower/audit/[a-z0-9][a-z0-9_-]{0,63}", name) and _SHA40_RE.fullmatch(sha)
                    and status in ("queued", "in_progress", "completed")
                    and (conclusion is None or (status == "completed" and conclusion in conclusions))):
                return "publish_audit_check_run"
    raise PermissionProfileError("invalid or disabled PR ops mutation")


class GitHubAppClient:
    """Bounded, metadata-only GitHub REST client backed by an InstallationTokenProvider."""

    def __init__(
        self,
        token_provider: InstallationTokenProvider,
        *,
        allowlist: RepositoryAllowlist | None = None,
        profile: PermissionProfile | None = None,
        transport: HttpTransport | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        max_etag_entries: int = DEFAULT_MAX_ETAG_ENTRIES,
        max_rate_limit_retries: int = DEFAULT_MAX_RATE_LIMIT_RETRIES,
        max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS,
        timeout_seconds: float = 30.0,
        actions_read_enabled: bool | None = None,
        allow_checks_write: bool | None = None,
        allow_single_file_config_read: bool | None = None,
        allow_policy_auto_read: bool | None = None,
        allow_private_policy_read: bool | None = None,
        repo_default_branches: Mapping[str, str] | None = None,
        status_creator_login: str | None = None,
        shadow_status_context: str | None = None,
        repo_status_contexts: Mapping[str, str | None] | None = None,
        allow_auto_merge: bool = False,
    ) -> None:
        self._token_provider = token_provider
        self._allowlist = allowlist or token_provider.config.repository_allowlist
        self._profile = profile or token_provider.config.profile
        self._allow_checks_write = token_provider.config.allow_checks_write is True and (allow_checks_write is None or allow_checks_write is True)
        validated_shadow = validate_shadow_status_context(shadow_status_context)
        self._allowed_status_contexts: frozenset[str] = (
            frozenset({GATE_STATUS_CONTEXT, validated_shadow}) if validated_shadow is not None else frozenset({GATE_STATUS_CONTEXT})
        )
        self._repo_status_contexts: dict[str, str | None] | None = None
        if repo_status_contexts is not None:
            normalized_map: dict[str, str | None] = {}
            for raw_repo, raw_ctx in repo_status_contexts.items():
                slug_key = self._allowlist.assert_allowed(raw_repo)
                if raw_ctx is not None:
                    ctx_val = str(raw_ctx).strip()
                    if ctx_val not in self._allowed_status_contexts or ctx_val not in ALLOWED_GATE_STATUS_CONTEXTS:
                        raise PermissionProfileError(f"forbidden status context {raw_ctx!r} for {slug_key!r}")
                    normalized_map[slug_key] = ctx_val
                else:
                    normalized_map[slug_key] = None
            self._repo_status_contexts = normalized_map
        self._actions_read_enabled = (
            token_provider.config.allow_actions_read
            if actions_read_enabled is None
            else bool(actions_read_enabled)
        )
        env_auto = os.environ.get("CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ", "").strip().lower() in {"1", "true", "yes", "on"}
        env_cfg = os.environ.get("CODE_MOWER_GITHUB_APP_ALLOW_CONFIG_READ", "").strip().lower() in {"1", "true", "yes", "on"}
        self._allow_private_policy_read = token_provider.config.allow_contents_read is True if allow_private_policy_read is None else bool(allow_private_policy_read)
        self._allow_policy_auto_read = (env_auto or self._allow_private_policy_read) if allow_policy_auto_read is None else bool(allow_policy_auto_read)
        if self._allow_private_policy_read and (not self._profile.allows_pr_ops or token_provider.config.allow_contents_read is not True or allow_single_file_config_read is False or allow_policy_auto_read is False):
            raise PermissionProfileError("allow_private_policy_read requires profile 'active_pr_ops' with allow_contents_read=True")
        if self._allow_policy_auto_read and allow_single_file_config_read is False:
            raise PermissionProfileError("allow_policy_auto_read requires allow_single_file_config_read")
        self._allow_single_file_config_read = (env_cfg or self._allow_policy_auto_read or self._allow_private_policy_read) if allow_single_file_config_read is None else bool(allow_single_file_config_read)
        if type(allow_auto_merge) is not bool:
            raise PermissionProfileError("allow_auto_merge must be a boolean")
        self._allow_auto_merge = allow_auto_merge
        if self._allow_auto_merge and (self._profile.name != "active_pr_ops" or not self._profile.allows_pr_ops or token_provider.config.profile.name != "active_pr_ops" or token_provider.config.allow_auto_merge is not True):
            raise PermissionProfileError("allow_auto_merge requires profile 'active_pr_ops' with token_provider.config.allow_auto_merge=True")
        self._default_branch_lock, self._repo_private = threading.Lock(), {}
        self._repo_default_branches: dict[str, str] = {self._allowlist.assert_allowed(r): b for r, b in (repo_default_branches or {}).items() if _is_safe_default_branch_ref(b)}
        self._status_creator_lock = threading.Lock()
        self._active_patch_auth: dict[int, tuple[str, int, str]] = {}
        self._status_creator_login: str | None = self._resolve_initial_status_creator(
            status_creator_login, token_provider.config.app_slug
        )
        self._api_base_url = token_provider.config.api_base_url
        self._transport = transport or _default_api_transport
        self._clock = clock or time.time
        self._monotonic = clock if clock is not None else time.monotonic
        self._sleep = sleep or time.sleep
        self._max_etag_entries = max(1, int(max_etag_entries))
        self._max_rate_limit_retries = max(0, int(max_rate_limit_retries))
        self._max_backoff_seconds = max(0.0, float(max_backoff_seconds))
        self._timeout_seconds = float(timeout_seconds)
        self._etag_lock = threading.Lock()
        self._etags: OrderedDict[str, str] = OrderedDict()
        self._rate_limit_lock = threading.Lock()
        self._rate_limit_until: dict[int | str, float] = {}
        self._last_rate_limit: RateLimitInfo | None = None
        self._last_rate_limit_by_scope: dict[int | str, RateLimitInfo] = {}
        self._backoff_events: deque[dict[str, Any]] = deque(maxlen=DEFAULT_MAX_BACKOFF_EVENTS)

    @staticmethod
    def _resolve_initial_status_creator(
        explicit_login: str | None,
        app_slug: str | None,
    ) -> str | None:
        cleaned_login = str(explicit_login or "").strip().lower()
        if cleaned_login:
            return cleaned_login
        cleaned_slug = str(app_slug or "").strip().lower()
        if not cleaned_slug:
            return None
        return cleaned_slug if cleaned_slug.endswith("[bot]") else f"{cleaned_slug}[bot]"

    @property
    def status_creator_login(self) -> str | None:
        with self._status_creator_lock:
            return self._status_creator_login

    @property
    def allowlist(self) -> RepositoryAllowlist:
        return self._allowlist

    @property
    def profile(self) -> PermissionProfile:
        return self._profile

    @property
    def token_provider(self) -> InstallationTokenProvider:
        return self._token_provider

    @property
    def actions_read_enabled(self) -> bool:
        return self._actions_read_enabled

    @property
    def allow_checks_write(self) -> bool:
        return self._allow_checks_write

    @property
    def allow_single_file_config_read(self) -> bool:
        return self._allow_single_file_config_read

    @property
    def allow_policy_auto_read(self) -> bool:
        return self._allow_policy_auto_read

    @property
    def allow_private_policy_read(self) -> bool:
        return self._allow_private_policy_read

    @property
    def allow_auto_merge(self) -> bool:
        return self._allow_auto_merge

    @property
    def backoff_events(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._backoff_events)

    @property
    def last_rate_limit(self) -> RateLimitInfo | None:
        with self._rate_limit_lock:
            return self._last_rate_limit

    def last_rate_limit_for(self, repo: str | None = None) -> RateLimitInfo | None:
        with self._rate_limit_lock:
            return self._last_rate_limit_by_scope.get(self._rate_limit_scope(repo)) if repo is not None else self._last_rate_limit

    def get_cached_etag(self, path: str) -> str | None:
        with self._etag_lock:
            return self._etags.get(path)

    def set_cached_etag(self, path: str, etag: str) -> None:
        cleaned = str(etag or "").strip()
        if not cleaned:
            return
        with self._etag_lock:
            self._etags[path] = cleaned
            self._etags.move_to_end(path)
            while len(self._etags) > self._max_etag_entries:
                self._etags.popitem(last=False)

    def clear_cached_etag(self, path: str) -> None:
        with self._etag_lock:
            self._etags.pop(path, None)

    def export_etags(self) -> dict[str, str]:
        with self._etag_lock:
            return dict(self._etags)

    def load_etags(self, mapping: Mapping[str, str]) -> None:
        for path, etag in mapping.items():
            if isinstance(path, str) and isinstance(etag, str):
                self.set_cached_etag(path, etag)

    def _rate_limit_scope(self, repo: str | None, installation_id: int | None = None) -> int | str:
        return installation_id or (self._token_provider.mapped_installation_id(repo) if repo is not None else None) or repo or self._token_provider.config.installation_id or "__default__"

    def _record_rate_limit_deadline(self, wait_seconds: float, *, repo: str | None = None, installation_id: int | None = None) -> float:
        """Record a thread-safe shared rate-limit deadline across all client requests."""

        if wait_seconds <= 0:
            return 0.0
        scope, now_mono = self._rate_limit_scope(repo, installation_id), self._monotonic()
        with self._rate_limit_lock:
            self._rate_limit_until[scope] = max(self._rate_limit_until.get(scope, 0.0), now_mono + wait_seconds)
            return max(0.0, self._rate_limit_until[scope] - now_mono)

    def _check_shared_rate_limit(self, method: str, path: str, *, repo: str | None = None, installation_id: int | None = None) -> None:
        """Fail fast without sending transport requests while a shared deadline is active."""

        scope, now_mono = self._rate_limit_scope(repo, installation_id), self._monotonic()
        with self._rate_limit_lock:
            if (until := self._rate_limit_until.get(scope)) is None:
                return
            if (remaining := until - now_mono) <= 0:
                self._rate_limit_until.pop(scope, None)
                return
        raise GitHubAppRateLimitError(
            f"GitHub API {method} {path} deferred by active shared rate-limit deadline "
            f"({remaining:.1f}s remaining)",
            http_status=429,
            retry_after_seconds=remaining,
        )

    def _record_repo_meta(self, repo: str, base_repo: Any) -> None:
        slug = self._allowlist.assert_allowed(repo)
        with self._default_branch_lock:
            if isinstance(base_repo, Mapping) and isinstance(br := base_repo.get("default_branch"), str) and _is_safe_default_branch_ref(br):
                self._repo_default_branches[slug] = br
            self._repo_private[slug] = priv if isinstance(base_repo, Mapping) and type(priv := base_repo.get("private")) is bool else None
    def _known_repo_meta(self, slug: str) -> tuple[str | None, bool | None]:
        with self._default_branch_lock:
            return self._repo_default_branches.get(slug.lower()), self._repo_private.get(slug.lower())

    def _validate_request_policy(
        self,
        upper_method: str,
        path: str,
        body: Mapping[str, Any] | None,
    ) -> None:
        """Enforce allowlist, metadata-only scope, and permitted mutation endpoints centrally."""

        if not path.startswith("/"):
            raise ValueError(f"GitHub API path must start with '/': {path!r}")
        base_path, _, _query = path.partition("?")
        if "#" in base_path or any(ch.isspace() or ord(ch) < 32 for ch in base_path):
            raise PermissionProfileError(f"GitHub API path contains invalid characters: {path!r}")
        if _ENCODED_TRAVERSAL_RE.search(base_path) or "\\" in base_path:
            raise PermissionProfileError(
                f"GitHub API path contains forbidden traversal encoding: {path!r}"
            )

        segments = base_path.split("/")
        # Leading "/" produces segments[0] == ""; every remaining segment must be non-empty
        # and free of dot-segments so paths cannot escape /repos/{owner}/{repo}.
        tail_segments = segments[1:]
        if not tail_segments or any(seg in {"", ".", ".."} for seg in tail_segments):
            raise PermissionProfileError(
                f"GitHub API path must be canonical without empty or dot segments: {path!r}"
            )
        if len(tail_segments) < 3 or tail_segments[0] != "repos":
            raise RepositoryNotAllowedError(
                f"GitHub API path {path!r} escapes allowlisted /repos/{{owner}}/{{repo}} scope"
            )
        owner = unquote(tail_segments[1])
        repo_name = unquote(tail_segments[2])
        if "/" in owner or "/" in repo_name or "\\" in owner or "\\" in repo_name:
            raise RepositoryNotAllowedError(
                f"GitHub API path {path!r} contains invalid repository segment"
            )
        slug = self._allowlist.assert_allowed(f"{owner}/{repo_name}")

        repo_subpath = tail_segments[3:]
        params = parse_qsl(_query, keep_blank_values=True) if (_query and not _ENCODED_TRAVERSAL_RE.search(_query)) else []
        expected_branch, known_private = self._known_repo_meta(slug)
        pr_ops = self._profile.name == self._token_provider.config.profile.name == "active_pr_ops" and self._profile.allows_pr_ops
        repo_active = self._repo_status_contexts is None or self._repo_status_contexts.get(slug) == GATE_STATUS_CONTEXT
        auto_merge_ok = self._allow_auto_merge and pr_ops and self._token_provider.config.allow_auto_merge is True and repo_active
        allow_cfg = self._allow_single_file_config_read and upper_method == "GET" and tuple(repo_subpath) in _ALLOWED_POLICY_SUBPATHS and expected_branch is not None and params == [("ref", expected_branch)] and ((self._allow_private_policy_read and pr_ops and self._token_provider.config.allow_contents_read is True) or known_private is False)
        if not allow_cfg and repo_subpath and (
            repo_subpath[0] in _FORBIDDEN_CONTENT_RESOURCES
            or (
                len(repo_subpath) >= 2
                and repo_subpath[0] == "git"
                and repo_subpath[1] in {"blobs", "trees"}
            )
        ):
            raise PermissionProfileError(
                f"GitHub API content/blob endpoint {path!r} is forbidden by metadata-only policy"
            )

        resource = "/".join(repo_subpath)
        if re.fullmatch(r"pulls/[^/]+/(?:commits|reviews/[^/]+/comments)", unquote(resource), re.I):
            valid_path = re.fullmatch(r"pulls/[1-9][0-9]*/(?:commits|reviews/[1-9][0-9]*/comments)", resource)
            if upper_method != "GET" or not pr_ops or not valid_path:
                raise PermissionProfileError("invalid or disabled PR ops read")
            return
        if upper_method == "PUT":
            if (auto_merge_ok and "?" not in path and len(repo_subpath) == 3 and repo_subpath[0] == "pulls"
                    and re.fullmatch(r"[1-9][0-9]*", repo_subpath[1]) is not None and repo_subpath[2] == "merge"
                    and isinstance(body, Mapping) and set(body) == {"sha", "commit_title", "commit_message", "merge_method"}
                    and body.get("merge_method") == "squash" and isinstance(body.get("sha"), str) and _SHA40_RE.fullmatch(body["sha"]) is not None
                    and isinstance(body.get("commit_title"), str) and bool(body["commit_title"].strip())
                    and isinstance(body.get("commit_message"), str) and bool(body["commit_message"].strip())):
                return
            if (auto_merge_ok and "?" not in path and len(repo_subpath) == 3 and repo_subpath[0] == "pulls"
                    and re.fullmatch(r"[1-9][0-9]*", repo_subpath[1]) is not None and repo_subpath[2] == "update-branch"
                    and isinstance(body, Mapping) and set(body) == {"expected_head_sha"}
                    and isinstance(body.get("expected_head_sha"), str) and _SHA40_RE.fullmatch(body["expected_head_sha"]) is not None):
                return
            raise PermissionProfileError(f"PUT {path!r} is forbidden or invalid under auto-merge policy")
        if upper_method in {"POST", "PATCH", "DELETE"} and repo_subpath and repo_subpath[0] in {"issues", "check-runs"}:
            if not pr_ops or "?" in path:
                raise PermissionProfileError("PR ops writes require active_pr_ops and no query")
            op = _pr_ops_mutation(upper_method, repo_subpath, body, self._allow_checks_write)
            if (op in {"create_p2_followup_issue", "post_p2_graduation_comment", "post_steward_ci_comment"} or (op == "publish_audit_check_run" and repo_subpath[0] == "issues")) and not repo_active:
                raise PermissionProfileError(f"{op} requires active publish mode for {slug!r}")
            if upper_method == "PATCH":
                marker = _rolling_comment_marker_from_body(body.get("body") if isinstance(body, Mapping) else None)
                with self._status_creator_lock:
                    auth = self._active_patch_auth.get(threading.get_ident())
                if not marker or auth != (slug, int(repo_subpath[2]), marker):
                    raise PermissionProfileError("PATCH requires live verified bot-authored rolling comment ownership")
            self._profile.assert_mutation_allowed(op)
            return
        if upper_method in {"GET", "HEAD"}:
            if not repo_subpath or repo_subpath[0] not in _ALLOWED_GET_RESOURCE_ROOTS:
                raise PermissionProfileError(f"GitHub API endpoint {path!r} is outside metadata-only allowlist")
            if repo_subpath and repo_subpath[0] == "compare" and (len(repo_subpath) != 2 or not _COMPARE_SHA_PAIR_RE.fullmatch(repo_subpath[1]) or known_private is not False):
                raise PermissionProfileError(f"GitHub compare endpoint {path!r} is forbidden or invalid")
            if repo_subpath and repo_subpath[0] == "commits":
                is_allowed_commit_metadata = (
                    len(repo_subpath) == 3
                    and bool(_SHA40_RE.match(repo_subpath[1]))
                    and repo_subpath[2] in {"check-runs", "statuses", "pulls"}
                )
                if not is_allowed_commit_metadata:
                    raise PermissionProfileError(
                        f"GitHub commit endpoint {path!r} is forbidden by metadata-only policy; "
                        "only /commits/{sha}/(check-runs|statuses|pulls) are permitted"
                    )
            if repo_subpath and repo_subpath[0] == "actions":
                is_allowed_actions_run = (
                    self._actions_read_enabled
                    and upper_method == "GET"
                    and (
                        (
                            len(repo_subpath) == 3
                            and repo_subpath[1] == "runs"
                            and repo_subpath[2].isdigit()
                            and int(repo_subpath[2]) > 0
                        )
                        or (
                            len(repo_subpath) == 4
                            and repo_subpath[1] == "runs"
                            and repo_subpath[2].isdigit()
                            and int(repo_subpath[2]) > 0
                            and repo_subpath[3] == "jobs"
                        )
                    )
                )
                if not is_allowed_actions_run:
                    raise PermissionProfileError(
                        f"GitHub Actions endpoint {path!r} requires explicit actions_read_enabled=True "
                        "and is restricted to GET /actions/runs/{{run_id}}[/jobs]"
                    )
            return
        if upper_method == "POST":
            is_commit_status = (
                len(repo_subpath) == 2
                and repo_subpath[0] == "statuses"
                and bool(_SHA40_RE.match(repo_subpath[1]))
            )
            if not is_commit_status:
                raise PermissionProfileError(
                    f"POST {path!r} is forbidden; only /repos/{{owner}}/{{repo}}/statuses/{{sha}} "
                    "is permitted under ADR #1146"
                )
            self._profile.assert_mutation_allowed("post_bounded_status")
            posted_context = str(body.get("context") or "").strip() if isinstance(body, Mapping) else ""
            if posted_context not in self._allowed_status_contexts or posted_context not in ALLOWED_GATE_STATUS_CONTEXTS:
                allowed = ", ".join(sorted(self._allowed_status_contexts))
                raise PermissionProfileError(
                    f"POST {path!r} must publish strictly an allowed context ({allowed})"
                )
            if self._repo_status_contexts is not None:
                expected_repo_ctx = self._repo_status_contexts.get(f"{owner}/{repo_name}".lower())
                if expected_repo_ctx is None or posted_context != expected_repo_ctx:
                    raise PermissionProfileError(
                        f"POST {path!r} context {posted_context!r} violates single-writer policy for {owner}/{repo_name}"
                    )
            return
        raise PermissionProfileError(
            f"HTTP method {upper_method!r} on {path!r} is forbidden by GitHub App policy"
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        use_etag: bool = False,
        store_etag: bool = True,
        accept: str = "application/vnd.github+json",
        halt_on_not_found: bool = False,
        halt_on_forbidden: bool = True,
        halt_on_unauthorized: bool = True,
        token_override: InstallationToken | None = None,
        allow_retry: bool = True,
    ) -> GitHubAPIResponse:
        """Issue one authenticated GitHub REST request with boundary enforcement."""

        upper_method = method.upper()
        lowered_accept = str(accept or "").strip().lower()
        if any(token in lowered_accept for token in DISALLOWED_ACCEPT_TOKENS):
            raise GitHubAppAuthError(
                f"disallowed Accept media type {accept!r}; metadata-only JSON required"
            )
        self._validate_request_policy(upper_method, path, body)
        segs = path.partition("?")[0].split("/")
        slug = f"{unquote(segs[2])}/{unquote(segs[3])}".lower()
        if upper_method == "PUT":
            if not self._is_valid_put_token(token_override, slug):
                raise PermissionProfileError("PUT request requires a valid unexpired single-repository contents:write + pull_requests:write token")
            allow_retry = False

        self._token_provider.assert_not_halted(repo=slug)
        self._check_shared_rate_limit(upper_method, path, repo=slug)

        encoded_body = (
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
            if body is not None
            else None
        )
        url = f"{self._api_base_url}{path}"
        retried_on_401 = False
        force_refresh_next = False
        rate_limit_attempt = 0

        while True:
            try:
                token = token_override if token_override is not None else self._token_provider.get_token(repo=slug, force_refresh=force_refresh_next)
            except GitHubAppRateLimitError as exc:
                if exc.retry_after_seconds is not None and exc.retry_after_seconds > 0:
                    self._record_rate_limit_deadline(exc.retry_after_seconds, repo=slug, installation_id=getattr(exc, "installation_id", None))
                raise
            req_iid = getattr(token, "installation_id", None)
            self._check_shared_rate_limit(upper_method, path, repo=slug, installation_id=req_iid)
            force_refresh_next = False
            headers: dict[str, str] = {
                "Accept": accept,
                "Authorization": f"Bearer {token.token}",
                "User-Agent": "code-mower-github-app/1.7",
                "X-GitHub-Api-Version": GITHUB_API_VERSION,
            }
            if encoded_body is not None:
                headers["Content-Type"] = "application/json"
            if upper_method == "GET" and use_etag:
                cached_etag = self.get_cached_etag(path)
                if cached_etag:
                    headers["If-None-Match"] = cached_etag

            raw_response = self._transport(
                upper_method,
                url,
                headers,
                encoded_body,
                self._timeout_seconds,
            )
            now_ts = self._clock()
            rate_limit = parse_rate_limit_headers(raw_response.headers, now=now_ts)
            if (
                rate_limit.limit is not None
                or rate_limit.remaining is not None
                or rate_limit.reset_at is not None
            ):
                with self._rate_limit_lock:
                    self._last_rate_limit = rate_limit
                    self._last_rate_limit_by_scope[self._rate_limit_scope(slug, req_iid)] = rate_limit
            response_etag = raw_response.headers.get("etag")

            if raw_response.status == 304:
                return GitHubAPIResponse(
                    status=304,
                    payload=None,
                    not_modified=True,
                    etag=response_etag or self.get_cached_etag(path),
                    rate_limit=rate_limit,
                )

            if 300 <= raw_response.status < 400:
                raise GitHubAPIError(
                    upper_method,
                    path,
                    raw_response.status,
                    "HTTP redirect rejected by fail-closed repository allowlist and endpoint policy",
                )

            if is_rate_limit_response(raw_response.status, rate_limit, raw_response.body):
                secondary_rl = is_secondary_rate_limit_response(
                    raw_response.status, rate_limit, raw_response.body
                )
                required_wait = required_rate_limit_wait_seconds(
                    rate_limit,
                    now=now_ts,
                    secondary=secondary_rl,
                    attempt=rate_limit_attempt,
                )
                if required_wait is not None and required_wait > self._max_backoff_seconds:
                    effective_wait = self._record_rate_limit_deadline(required_wait, repo=slug, installation_id=req_iid)
                    # Honor server-provided rate-limit reset deadlines instead of sleeping a
                    # shorter capped duration and retrying prematurely.
                    raise GitHubAppRateLimitError(
                        f"GitHub API {upper_method} {path} rate-limited with HTTP "
                        f"{raw_response.status} (required wait {effective_wait:.1f}s exceeds "
                        f"max_backoff_seconds={self._max_backoff_seconds:.1f}s)",
                        http_status=raw_response.status,
                        retry_after_seconds=effective_wait,
                    )
                delay = compute_backoff_seconds(
                    rate_limit,
                    now=now_ts,
                    attempt=rate_limit_attempt,
                    max_backoff_seconds=self._max_backoff_seconds,
                    secondary=secondary_rl,
                )
                if delay > 0:
                    self._record_rate_limit_deadline(delay, repo=slug, installation_id=req_iid)
                if not allow_retry or rate_limit_attempt >= self._max_rate_limit_retries:
                    raise RateLimitExceededError(upper_method, path, raw_response.status, delay)
                self._backoff_events.append(
                    {
                        "method": upper_method,
                        "path": path,
                        "status": raw_response.status,
                        "attempt": rate_limit_attempt + 1,
                        "delay_seconds": delay,
                    }
                )
                local_wait_until = self._monotonic() + delay
                self._sleep(delay)
                # If another thread recorded a longer deadline while we slept, honor it.
                scope = self._rate_limit_scope(slug, req_iid)
                with self._rate_limit_lock:
                    scope_until = self._rate_limit_until.get(scope)
                    extended = (
                        scope_until is not None
                        and scope_until > local_wait_until + 0.05
                    )
                if extended:
                    self._check_shared_rate_limit(upper_method, path, repo=slug, installation_id=req_iid)
                rate_limit_attempt += 1
                continue

            if raw_response.status == 401 and allow_retry and token_override is None and not retried_on_401:
                # Try one forced token refresh in case the installation token expired early.
                retried_on_401 = True
                force_refresh_next = True
                continue

            if (halt_on_unauthorized and raw_response.status == 401) or (halt_on_forbidden and raw_response.status == 403) or (
                halt_on_not_found and raw_response.status == 404
            ):
                diagnostic = self._token_provider.record_auth_failure(
                    raw_response.status,
                    endpoint=path,
                    repo=slug,
                    installation_id=req_iid,
                )
                raise InstallationRevokedError(
                    f"GitHub API {upper_method} {path} rejected with HTTP {raw_response.status}",
                    diagnostic=diagnostic,
                )

            if not 200 <= raw_response.status < 300:
                raise GitHubAPIError(upper_method, path, raw_response.status)

            if upper_method == "GET" and use_etag and store_etag and response_etag:
                self.set_cached_etag(path, response_etag)

            if not raw_response.body:
                decoded: Any = None
            else:
                try:
                    decoded = json.loads(raw_response.body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise GitHubAPIError(
                        upper_method, path, raw_response.status, "invalid JSON payload"
                    ) from exc
                decoded = strip_disallowed_fields(decoded)

            # Proactive pacing when primary rate limit is exhausted on a 2xx response.
            if rate_limit.remaining == 0 and rate_limit.reset_at is not None:
                required_wait = required_rate_limit_wait_seconds(rate_limit, now=now_ts)
                if required_wait is not None and required_wait > 0:
                    self._record_rate_limit_deadline(required_wait, repo=slug, installation_id=req_iid)
                    if required_wait <= self._max_backoff_seconds:
                        self._backoff_events.append(
                            {
                                "method": upper_method,
                                "path": path,
                                "status": raw_response.status,
                                "attempt": 0,
                                "delay_seconds": required_wait,
                            }
                        )
                        self._sleep(required_wait)

            link_header = str(raw_response.headers.get("link") or "").strip()
            has_next_page = bool(_LINK_NEXT_RE.search(link_header))
            return GitHubAPIResponse(
                status=raw_response.status,
                payload=decoded,
                not_modified=False,
                etag=response_etag,
                rate_limit=rate_limit,
                has_next_page=has_next_page,
                has_link_header=bool(link_header),
            )

    def _repo_prefix(self, repo: str) -> str:
        slug = self._allowlist.assert_allowed(repo)
        owner, name = slug.split("/", 1)
        return f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}"

    def open_pulls_etag_path(self, repo: str, *, per_page: int = 50) -> str:
        """Canonical page-1 path key used for caching ``list_open_pulls`` ETags."""

        prefix = self._repo_prefix(repo)
        return (
            f"{prefix}/pulls?state=open&sort=updated&direction=desc"
            f"&per_page={per_page}&page=1"
        )

    def list_open_pulls(
        self,
        repo: str,
        *,
        per_page: int = 50,
        max_pages: int = 10,
        use_etag: bool = True,
        update_etag: bool | None = None,
    ) -> tuple[list[dict[str, Any]], bool, str | None]:
        """List open pull requests for an allowlisted repository with ETag support."""

        should_update_etag = use_etag if update_etag is None else update_etag

        prefix = self._repo_prefix(repo)
        items: list[dict[str, Any]] = []
        first_etag: str | None = None
        page1_path = ""
        reached_terminal_page = False
        single_page = False
        for page in range(1, max_pages + 1):
            path = (
                f"{prefix}/pulls?state=open&sort=updated&direction=desc"
                f"&per_page={per_page}&page={page}"
            )
            resp = self.request(
                "GET",
                path,
                use_etag=(use_etag and page == 1),
                store_etag=False,
                halt_on_not_found=True,
            )
            if page == 1:
                page1_path = path
                first_etag = resp.etag
                if resp.not_modified:
                    return [], True, first_etag
            if not isinstance(resp.payload, list):
                raise GitHubAPIError("GET", path, 502, "open PR response was not a JSON array")
            page_items = resp.payload
            items.extend(item for item in page_items if isinstance(item, dict))
            for item in page_items:
                if isinstance(item, dict):
                    self._record_repo_meta(repo, (item.get("base") or {}).get("repo"))
            if resp.has_next_page:
                has_more = True
            elif resp.has_link_header:
                # Server explicitly provided Link header without rel="next" -> exact terminal page.
                has_more = False
            elif page < max_pages:
                has_more = len(page_items) >= per_page
            else:
                # At max_pages with no rel="next" Link header -> exact-multiple terminal page.
                has_more = False
            if not has_more:
                reached_terminal_page = True
                single_page = page == 1 and (len(page_items) < per_page or resp.has_link_header)
                break
        if not reached_terminal_page:
            if page1_path:
                self.clear_cached_etag(page1_path)
            raise GitHubAPIError(
                "GET",
                page1_path or f"{prefix}/pulls",
                502,
                f"open PR listing exceeded max_pages={max_pages} pagination limit",
            )
        if should_update_etag:
            if single_page and page1_path and first_etag:
                self.set_cached_etag(page1_path, first_etag)
                return items, False, first_etag
            # Multi-page collections cannot be validated by page 1's ETag alone;
            # evict any stale single-page ETag so page 2+ changes are never skipped.
            if page1_path:
                self.clear_cached_etag(page1_path)
        return items, False, None

    def get_pull_request(
        self,
        repo: str,
        pr_number: int,
        *,
        use_etag: bool = False,
        halt_on_forbidden: bool = True,
        halt_on_unauthorized: bool = True,
        allow_retry: bool = True,
    ) -> dict[str, Any] | None:
        prefix = self._repo_prefix(repo)
        resp = self.request("GET", f"{prefix}/pulls/{int(pr_number)}", use_etag=use_etag, halt_on_forbidden=halt_on_forbidden, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry)
        if resp.not_modified:
            return None
        if not isinstance(resp.payload, dict):
            raise GitHubAPIError("GET", f"{prefix}/pulls/{int(pr_number)}", resp.status)
        self._record_repo_meta(repo, (resp.payload.get("base") or {}).get("repo"))
        return resp.payload

    def _list_pr_ops(self, path: str, per_page: int, max_pages: int, *, halt_on_forbidden: bool = True, halt_on_unauthorized: bool = True, allow_retry: bool = True) -> list[dict[str, Any]]:
        if type(per_page) is not int or not 1 <= per_page <= 100:
            raise ValueError("per_page must be between 1 and 100")
        items: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            resp = self.request("GET", f"{path}?per_page={per_page}&page={page}", halt_on_forbidden=halt_on_forbidden, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry)
            if not isinstance(resp.payload, list) or not all(isinstance(row, dict) for row in resp.payload):
                raise GitHubAPIError("GET", path, 502, "expected an array of objects")
            items.extend(resp.payload)
            if not resp.has_next_page and (resp.has_link_header or len(resp.payload) < per_page):
                return items
        raise GitHubAPIError("GET", path, 502, f"PR metadata exceeded max_pages={max_pages}")

    def list_pull_commits(self, repo: str, pr_number: int, *, per_page: int = 100, max_pages: int = 10, halt_on_forbidden: bool = True, halt_on_unauthorized: bool = True, allow_retry: bool = True) -> list[dict[str, Any]]:
        return self._list_pr_ops(f"{self._repo_prefix(repo)}/pulls/{_positive_id(pr_number)}/commits", per_page, max_pages, halt_on_forbidden=halt_on_forbidden, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry)

    def list_pull_review_comments(self, repo: str, pr_number: int, review_id: int, *, per_page: int = 100, max_pages: int = 10) -> list[dict[str, Any]]:
        path = f"{self._repo_prefix(repo)}/pulls/{_positive_id(pr_number)}/reviews/{_positive_id(review_id)}/comments"
        return self._list_pr_ops(path, per_page, max_pages)

    def _learn_creator_login(self, payload: Any, *, field: str = "user") -> None:
        if isinstance(payload, Mapping) and isinstance(actor := payload.get(field), Mapping) and (learned := str(actor.get("login") or "").strip().lower()):
            with self._status_creator_lock: self._status_creator_login = self._status_creator_login or learned  # noqa: E701

    def _post_pr_ops[T](self, path: str, body: Mapping[str, Any], expected: type[T], *, halt_on_forbidden: bool = True, halt_on_unauthorized: bool = True, allow_retry: bool = True) -> T:
        payload = self.request("POST", path, body=body, halt_on_forbidden=halt_on_forbidden, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry).payload
        if not isinstance(payload, expected) or (isinstance(payload, list) and not all(isinstance(row, dict) for row in payload)):
            raise GitHubAPIError("POST", path, 502, "invalid PR ops response")
        return payload

    @staticmethod
    def _body_matches_p2_followup(it: Any, *, marker: str, safe_ids: Sequence[str], trusted: frozenset[str]) -> bool:
        return isinstance(it, Mapping) and str(((it.get("user") or {}).get("login")) or "").strip().lower() in trusted and marker in (body_str := str(it.get("body") or "")) and all(f"`{fid}`" in body_str.split(p2_graduation.P2_FOLLOWUP_ENTRY_MARKER_PREFIX, 1)[0] for fid in safe_ids)
    @staticmethod
    def _issue_matches_p2_followup(it: Any, *, marker: str, safe_ids: Sequence[str], trusted: frozenset[str], expected_number: int | None = None) -> bool:
        return isinstance(it, Mapping) and "pull_request" not in it and str(it.get("state") or "").lower() == "open" and type(it.get("number")) is int and it["number"] >= 1 and (expected_number is None or it["number"] == expected_number) and GitHubAppClient._body_matches_p2_followup(it, marker=marker, safe_ids=safe_ids, trusted=trusted)
    @staticmethod
    def _p2_followup_lookup_spec(*, pr_number: int, head_sha: str, remaining_finding_ids: Sequence[str], trusted_authors: Sequence[str]) -> tuple[tuple[str, ...], str, frozenset[str]]:
        safe_ids = p2_cap._normalize_finding_ids(remaining_finding_ids)
        return safe_ids, p2_graduation.format_p2_followup_entry_marker(pr_number=pr_number, head_sha=head_sha, remaining_finding_ids=safe_ids), frozenset(a for raw in trusted_authors if isinstance(raw, str) and (a := raw.strip().lower()) and a not in {"github-actions", "github-actions[bot]"})
    def find_p2_followup_issue(self, repo: str, *, pr_number: int, head_sha: str, remaining_finding_ids: Sequence[str], trusted_authors: Sequence[str], max_pages: int = 5) -> tuple[int | None, bool]:
        """Find an existing open P2 follow-up issue by trusted creator; returns ``(issue_number, truncated)``."""
        prefix, (safe_ids, marker, trusted) = self._repo_prefix(repo), self._p2_followup_lookup_spec(pr_number=pr_number, head_sha=head_sha, remaining_finding_ids=remaining_finding_ids, trusted_authors=trusted_authors)
        if not trusted: return None, False  # noqa: E701
        matches, truncated = [], False
        for creator in sorted(trusted):
            creator_q, done = quote(creator, safe=""), False
            for page in range(1, max_pages + 1):
                path = f"{prefix}/issues?state=open&creator={creator_q}&sort=created&direction=desc&per_page=100&page={page}"
                resp = self.request("GET", path, halt_on_forbidden=False)
                if not isinstance(resp.payload, list): raise GitHubAPIError("GET", path, 502, "issues listing response was not a JSON array")  # noqa: E701
                matches.extend(it["number"] for it in resp.payload if self._issue_matches_p2_followup(it, marker=marker, safe_ids=safe_ids, trusted=trusted))
                if not resp.has_next_page and (resp.has_link_header or len(resp.payload) < 100): done = True; break  # noqa: E701,E702
            truncated = truncated or not done
        return (min(matches) if matches else None), truncated
    def verify_p2_followup_issue(self, repo: str, issue_number: int, *, pr_number: int, head_sha: str, remaining_finding_ids: Sequence[str], trusted_authors: Sequence[str], check_comments: bool = True) -> bool:
        num, (safe_ids, marker, trusted) = _positive_id(issue_number), self._p2_followup_lookup_spec(pr_number=pr_number, head_sha=head_sha, remaining_finding_ids=remaining_finding_ids, trusted_authors=trusted_authors)
        if not trusted: return False  # noqa: E701
        try: resp = self.request("GET", f"{self._repo_prefix(repo)}/issues/{num}", halt_on_forbidden=False, halt_on_not_found=False)  # noqa: E701
        except GitHubAPIError as exc:
            if exc.status in {404, 410}: return False  # noqa: E701
            raise
        if not (isinstance(it := resp.payload, Mapping) and "pull_request" not in it and str(it.get("state") or "").lower() == "open" and it.get("number") == num): return False  # noqa: E701
        return self._body_matches_p2_followup(it, marker=marker, safe_ids=safe_ids, trusted=trusted) or (check_comments and any(self._body_matches_p2_followup(c, marker=marker, safe_ids=safe_ids, trusted=trusted) for c in self.list_issue_comments(repo, num)))
    def get_issue_comment(self, repo: str, comment_id: int, *, halt_on_unauthorized: bool = True, allow_retry: bool = True) -> dict[str, Any] | None:
        try: resp = self.request("GET", f"{self._repo_prefix(repo)}/issues/comments/{_positive_id(comment_id)}", halt_on_forbidden=False, halt_on_not_found=False, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry)  # noqa: E701
        except GitHubAPIError as exc:
            if exc.status in {404, 410}: return None  # noqa: E701
            raise
        return resp.payload if isinstance(resp.payload, dict) else None
    def create_issue(self, repo: str, *, title: str, body: str, labels: Sequence[str] = (), halt_on_forbidden: bool = False) -> dict[str, Any]:
        """Create a bounded P2 follow-up issue under ``active_pr_ops`` (``issues: write``)."""
        path, payload = f"{self._repo_prefix(repo)}/issues", {"title": title, "body": body, **({"labels": list(labels)} if labels else {})}
        created = self._post_pr_ops(path, payload, dict, halt_on_forbidden=halt_on_forbidden, allow_retry=False)
        if type(created.get("number")) is not int or created["number"] < 1: raise GitHubAPIError("POST", path, 502, "issue creation response missing positive issue number")  # noqa: E701
        self._learn_creator_login(created, field="user")
        return created

    def add_issue_labels(self, repo: str, issue_number: int, labels: Sequence[str]) -> list[dict[str, Any]]:
        return self._post_pr_ops(f"{self._repo_prefix(repo)}/issues/{_positive_id(issue_number)}/labels", {"labels": labels}, list)

    def remove_issue_label(self, repo: str, issue_number: int, label: str) -> Any:
        checked = assert_managed_pr_ops_label(label)
        return self.request("DELETE", f"{self._repo_prefix(repo)}/issues/{_positive_id(issue_number)}/labels/{quote(checked, safe='')}").payload

    def assign_issue(self, repo: str, issue_number: int, owner_login: str) -> dict[str, Any]:
        return self._post_pr_ops(f"{self._repo_prefix(repo)}/issues/{_positive_id(issue_number)}/assignees", {"assignees": [owner_login]}, dict)

    def post_managed_issue_comment(self, repo: str, issue_number: int, body: str, *, halt_on_forbidden: bool = True, halt_on_unauthorized: bool = True, allow_retry: bool = True) -> dict[str, Any]:
        posted = self._post_pr_ops(f"{self._repo_prefix(repo)}/issues/{_positive_id(issue_number)}/comments", {"body": body}, dict, halt_on_forbidden=halt_on_forbidden, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry)
        self._learn_creator_login(posted, field="user")
        return posted

    def update_managed_issue_comment(self, repo: str, comment_id: int, body: str, *, halt_on_forbidden: bool = True, halt_on_unauthorized: bool = True, allow_retry: bool = True, before_patch: Callable[[], bool] | None = None) -> dict[str, Any]:
        slug, cid = self._allowlist.assert_allowed(repo), _positive_id(comment_id)
        op = _comment_mutation(body)
        if op not in {"publish_audit_check_run", "post_steward_ci_comment"} or not (marker := _rolling_comment_marker_from_body(body)):
            raise PermissionProfileError("PATCH only permits rolling managed comments")
        pr_ops = self._profile.name == self._token_provider.config.profile.name == "active_pr_ops" and self._profile.allows_pr_ops
        repo_active = self._repo_status_contexts is None or self._repo_status_contexts.get(slug) == GATE_STATUS_CONTEXT
        if not pr_ops or (op == "publish_audit_check_run" and not self._allow_checks_write) or not repo_active:
            raise PermissionProfileError(f"PATCH requires active_pr_ops and active publish mode for {slug!r}")
        expected_bot = self.status_creator_login
        if not expected_bot:
            raise PermissionProfileError("PATCH requires known app bot login to verify comment ownership")
        existing = self.get_issue_comment(slug, cid, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry)
        user = existing.get("user") if isinstance(existing, Mapping) else None
        login = str(user.get("login") or "").strip().lower() if isinstance(user, Mapping) else ""
        user_type = str(user.get("type") or "").strip().lower() if isinstance(user, Mapping) else ""
        existing_marker = _rolling_comment_marker_from_body(existing.get("body") if isinstance(existing, Mapping) else None)
        if not existing or login != expected_bot or (user_type and user_type != "bot") or existing_marker != marker:
            raise PermissionProfileError("PATCH denied: target comment is not an existing app-authored rolling comment")
        if before_patch is not None and before_patch() is not True:
            raise PermissionProfileError("PATCH denied: publication authorization revoked before write")
        path, tid = f"{self._repo_prefix(slug)}/issues/comments/{cid}", threading.get_ident()
        with self._status_creator_lock:
            self._active_patch_auth[tid] = (slug, cid, marker)
        try:
            payload = self.request("PATCH", path, body={"body": body}, halt_on_forbidden=halt_on_forbidden, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry).payload
        finally:
            with self._status_creator_lock:
                self._active_patch_auth.pop(tid, None)
        if not isinstance(payload, dict):
            raise GitHubAPIError("PATCH", path, 502, "invalid PR ops response")
        self._learn_creator_login(payload, field="user")
        return payload

    def create_audit_check_run(self, repo: str, *, name: str, head_sha: str, status: str = "completed", conclusion: str | None = None,
                               output: Mapping[str, Any] | None = None, details_url: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"name": name, "head_sha": head_sha, "status": status}
        options = {"conclusion": conclusion, "output": dict(output) if isinstance(output, Mapping) else output, "details_url": details_url}
        body.update({key: value for key, value in options.items() if value is not None})
        return self._post_pr_ops(f"{self._repo_prefix(repo)}/check-runs", body, dict)

    def merge_pull_request(self, repo: str, pr_number: int, *, sha: str, commit_title: str, commit_message: str, merge_method: str = "squash") -> dict[str, Any]:
        """Single-shot atomic squash-merge using an uncached, single-repository token (zero blind retries)."""
        if not self._allow_auto_merge:
            raise PermissionProfileError("merge_pull_request requires allow_auto_merge=True on profile 'active_pr_ops'")
        slug = self._allowlist.assert_allowed(repo)
        num = _positive_id(pr_number)
        if merge_method != "squash":
            raise PermissionProfileError(f"auto-merge only permits merge_method='squash', got {merge_method!r}")
        cleaned_sha = str(sha or "").strip().lower()
        if _SHA40_RE.fullmatch(cleaned_sha) is None:
            raise ValueError(f"sha must be a 40-char hex SHA: {sha!r}")
        cleaned_title = commit_title.strip() if isinstance(commit_title, str) else ""
        cleaned_message = commit_message.strip() if isinstance(commit_message, str) else ""
        if not cleaned_title or not cleaned_message:
            raise ValueError("commit_title and commit_message must be non-empty strings")
        path = f"{self._repo_prefix(slug)}/pulls/{num}/merge"
        body = {"sha": cleaned_sha, "commit_title": cleaned_title, "commit_message": cleaned_message, "merge_method": "squash"}
        # Validate policy (including active repo mode) BEFORE minting a single-repo contents:write token.
        self._validate_request_policy("PUT", path, body)
        self._token_provider.assert_not_halted(repo=slug)
        merge_token = self._token_provider.mint_auto_merge_token(slug)
        try:
            resp = self.request("PUT", path, body=body, halt_on_forbidden=False, token_override=merge_token, allow_retry=False)
        except GitHubAPIError as exc:
            if exc.status in {405, 409}:
                return {"merged": False, "status": exc.status, "sha": None}
            raise
        if not isinstance(resp.payload, dict):
            raise GitHubAPIError("PUT", path, 502, "merge response was not a JSON object")
        return resp.payload

    def _is_valid_put_token(self, token_override: InstallationToken | None, slug: str) -> bool:
        allowed_perms = {"contents": "write", "pull_requests": "write", "metadata": "read"}
        return (
            isinstance(token_override, InstallationToken)
            and isinstance(token_override.token, str) and bool(token_override.token.strip())
            and isinstance(token_override.expires_at, datetime) and token_override.expires_at.tzinfo is not None
            and not token_override.is_expiring(now=datetime.fromtimestamp(self._clock(), tz=timezone.utc), refresh_skew_seconds=0)
            and token_override.repository_selection == "selected"
            and token_override.repositories == (slug,)
            and isinstance(token_override.permissions, Mapping)
            and token_override.permissions.get("contents") == "write"
            and token_override.permissions.get("pull_requests") == "write"
            and all(isinstance(k, str) and isinstance(v, str) and allowed_perms.get(k) == v for k, v in token_override.permissions.items())
        )

    def update_pr_branch(self, repo: str, pr_number: int, *, expected_head_sha: str, token_override: InstallationToken | None = None) -> dict[str, Any]:
        """Update a conflict-free behind-base PR branch using an ephemeral single-repo token."""
        if not self._allow_auto_merge:
            raise PermissionProfileError("update_pr_branch requires allow_auto_merge=True on profile 'active_pr_ops'")
        slug, num = self._allowlist.assert_allowed(repo), _positive_id(pr_number)
        cleaned_sha = str(expected_head_sha or "").strip().lower()
        if _SHA40_RE.fullmatch(cleaned_sha) is None:
            raise ValueError(f"expected_head_sha must be a 40-char hex SHA: {expected_head_sha!r}")
        if not self._is_valid_put_token(token_override, slug):
            raise PermissionProfileError("update_pr_branch requires a valid unexpired single-repository contents:write + pull_requests:write InstallationToken")
        path, body = f"{self._repo_prefix(slug)}/pulls/{num}/update-branch", {"expected_head_sha": cleaned_sha}
        self._validate_request_policy("PUT", path, body)
        self._token_provider.assert_not_halted(repo=slug)
        resp = self.request("PUT", path, body=body, halt_on_unauthorized=False, halt_on_forbidden=False, token_override=token_override, allow_retry=False)
        if not isinstance(resp.payload, dict):
            raise GitHubAPIError("PUT", path, 502, "update-branch response was not a JSON object")
        return resp.payload

    def list_pull_files_metadata(
        self,
        repo: str,
        pr_number: int,
        *,
        per_page: int = 100,
        max_pages: int = 30,
    ) -> list[dict[str, Any]]:
        """List PR file metadata with ``patch`` stripped at the HTTP boundary."""

        prefix = self._repo_prefix(repo)
        files: list[dict[str, Any]] = []
        reached_terminal_page = False
        for page in range(1, max_pages + 1):
            path = f"{prefix}/pulls/{int(pr_number)}/files?per_page={per_page}&page={page}"
            resp = self.request("GET", path)
            if not isinstance(resp.payload, list):
                raise GitHubAPIError("GET", path, 502, "PR files response was not a JSON array")
            page_items = resp.payload
            files.extend(item for item in page_items if isinstance(item, dict))
            if resp.has_next_page:
                has_more = True
            elif resp.has_link_header or page == max_pages:
                has_more = False
            else:
                has_more = len(page_items) >= per_page
            if not has_more:
                reached_terminal_page = True
                break
        if not reached_terminal_page:
            raise GitHubAPIError(
                "GET",
                f"{prefix}/pulls/{int(pr_number)}/files",
                502,
                f"PR files listing exceeded max_pages={max_pages} pagination limit",
            )
        return files

    def list_check_runs(
        self,
        repo: str,
        head_sha: str,
        *,
        per_page: int = 100,
        max_pages: int = 10,
        check_name: str | None = None,
        filter_mode: str | None = None,
    ) -> list[dict[str, Any]]:
        prefix = self._repo_prefix(repo)
        if not _SHA40_RE.match(str(head_sha or "")):
            raise ValueError(f"head_sha must be a 40-char hex SHA: {head_sha!r}")
        if filter_mode is not None and filter_mode not in {"latest", "all"}: raise ValueError(f"invalid check_runs filter_mode: {filter_mode!r}")  # noqa: E701
        extra_q = "".join(f"&{k}={quote(v, safe='')}" for k, v in (("check_name", check_name), ("filter", filter_mode)) if v)
        runs: list[dict[str, Any]] = []
        expected_total: int | None = None
        reached_terminal_page = False
        for page in range(1, max_pages + 1):
            path = (
                f"{prefix}/commits/{head_sha}/check-runs"
                f"?per_page={per_page}&page={page}{extra_q}"
            )
            resp = self.request("GET", path)
            if not isinstance(resp.payload, dict) or not isinstance(
                resp.payload.get("check_runs"), list
            ):
                raise GitHubAPIError("GET", path, 502, "check-runs response missing check_runs list")
            total_count = resp.payload.get("total_count")
            if type(total_count) is int and total_count >= 0:
                expected_total = (
                    total_count if expected_total is None else max(expected_total, total_count)
                )
            raw_runs = resp.payload["check_runs"]
            runs.extend(item for item in raw_runs if isinstance(item, dict))
            if resp.has_next_page or (expected_total is not None and len(runs) < expected_total):
                has_more = True
            elif resp.has_link_header or expected_total is not None or page == max_pages:
                has_more = False
            else:
                has_more = len(raw_runs) >= per_page
            if not has_more:
                reached_terminal_page = True
                break
            if not raw_runs:
                # Empty page while total_count/Link claims more items -> incomplete listing.
                break
        if not reached_terminal_page:
            raise GitHubAPIError(
                "GET",
                f"{prefix}/commits/{head_sha}/check-runs",
                502,
                f"check runs listing exceeded max_pages={max_pages} or returned incomplete total_count",
            )
        return runs

    def list_commit_statuses(
        self,
        repo: str,
        head_sha: str,
        *,
        per_page: int = 100,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        prefix = self._repo_prefix(repo)
        if not _SHA40_RE.match(str(head_sha or "")):
            raise ValueError(f"head_sha must be a 40-char hex SHA: {head_sha!r}")
        statuses: list[dict[str, Any]] = []
        reached_terminal_page = False
        for page in range(1, max_pages + 1):
            path = (
                f"{prefix}/commits/{head_sha}/statuses"
                f"?per_page={per_page}&page={page}"
            )
            resp = self.request("GET", path)
            if not isinstance(resp.payload, list):
                raise GitHubAPIError("GET", path, 502, "commit statuses response was not a JSON array")
            page_items = resp.payload
            statuses.extend(item for item in page_items if isinstance(item, dict))
            if resp.has_next_page:
                has_more = True
            elif resp.has_link_header or page == max_pages:
                has_more = False
            else:
                has_more = len(page_items) >= per_page
            if not has_more:
                reached_terminal_page = True
                break
        if not reached_terminal_page:
            raise GitHubAPIError(
                "GET",
                f"{prefix}/commits/{head_sha}/statuses",
                502,
                f"commit statuses listing exceeded max_pages={max_pages} pagination limit",
            )
        return statuses

    def list_pulls_for_commit(
        self,
        repo: str,
        head_sha: str,
        *,
        per_page: int = 100,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        """List pull requests associated with ``head_sha`` (requires only ``pull_requests: read``)."""

        prefix = self._repo_prefix(repo)
        if not _SHA40_RE.match(str(head_sha or "")):
            raise ValueError(f"head_sha must be a 40-char hex SHA: {head_sha!r}")
        pulls: list[dict[str, Any]] = []
        reached_terminal_page = False
        for page in range(1, max_pages + 1):
            path = (
                f"{prefix}/commits/{head_sha}/pulls"
                f"?per_page={per_page}&page={page}"
            )
            resp = self.request("GET", path)
            if not isinstance(resp.payload, list):
                raise GitHubAPIError(
                    "GET", path, 502, "commit pulls response was not a JSON array"
                )
            page_items = resp.payload
            pulls.extend(item for item in page_items if isinstance(item, dict))
            if resp.has_next_page:
                has_more = True
            elif resp.has_link_header or page == max_pages:
                has_more = False
            else:
                has_more = len(page_items) >= per_page
            if not has_more:
                reached_terminal_page = True
                break
        if not reached_terminal_page:
            raise GitHubAPIError(
                "GET",
                f"{prefix}/commits/{head_sha}/pulls",
                502,
                f"commit pulls listing exceeded max_pages={max_pages} pagination limit",
            )
        return pulls

    def find_latest_commit_status_for_context(
        self,
        repo: str,
        head_sha: str,
        context: str,
        *,
        per_page: int = 100,
        max_pages: int = 10,
    ) -> dict[str, Any] | None:
        """Return the newest commit status for ``context`` using bounded pagination.

        GitHub returns ``GET /commits/{sha}/statuses`` in reverse chronological
        order (newest first). This lookup is intended strictly for idempotent
        status publication (never for exhaustive gate evaluation):
        - Stops immediately as soon as the first matching ``context`` is seen.
        - If ``context`` is not found within ``max_pages`` (e.g., commits with
          >1,000 statuses), returns ``None`` instead of raising a truncation
          error so fail-closed status publication can still proceed safely.
        """

        prefix = self._repo_prefix(repo)
        if not _SHA40_RE.match(str(head_sha or "")):
            raise ValueError(f"head_sha must be a 40-char hex SHA: {head_sha!r}")
        cleaned_context = str(context or "").strip()
        if not cleaned_context:
            raise ValueError("context must be non-empty")
        for page in range(1, max_pages + 1):
            path = (
                f"{prefix}/commits/{head_sha}/statuses"
                f"?per_page={per_page}&page={page}"
            )
            resp = self.request("GET", path)
            if not isinstance(resp.payload, list):
                raise GitHubAPIError(
                    "GET", path, 502, "commit statuses response was not a JSON array"
                )
            page_items = resp.payload
            for item in page_items:
                if isinstance(item, dict) and str(item.get("context") or "") == cleaned_context:
                    return item
            if resp.has_next_page:
                has_more = True
            elif resp.has_link_header or page == max_pages:
                has_more = False
            else:
                has_more = len(page_items) >= per_page
            if not has_more or not page_items:
                return None
        return None

    def list_issue_comments(
        self,
        repo: str,
        pr_number: int,
        *,
        per_page: int = 100,
        max_pages: int = 20,
        halt_on_forbidden: bool = True,
        halt_on_unauthorized: bool = True,
        allow_retry: bool = True,
    ) -> list[dict[str, Any]]:
        prefix = self._repo_prefix(repo)
        comments: list[dict[str, Any]] = []
        reached_terminal_page = False
        for page in range(1, max_pages + 1):
            path = f"{prefix}/issues/{int(pr_number)}/comments?per_page={per_page}&page={page}"
            resp = self.request("GET", path, halt_on_forbidden=halt_on_forbidden, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry)
            if not isinstance(resp.payload, list):
                raise GitHubAPIError("GET", path, 502, "issue comments response was not a JSON array")
            page_items = resp.payload
            comments.extend(item for item in page_items if isinstance(item, dict))
            if resp.has_next_page:
                has_more = True
            elif resp.has_link_header or page == max_pages:
                has_more = False
            else:
                has_more = len(page_items) >= per_page
            if not has_more:
                reached_terminal_page = True
                break
        if not reached_terminal_page:
            raise GitHubAPIError(
                "GET",
                f"{prefix}/issues/{int(pr_number)}/comments",
                502,
                f"issue comments listing exceeded max_pages={max_pages} pagination limit",
            )
        return comments

    def list_pull_reviews(
        self,
        repo: str,
        pr_number: int,
        *,
        per_page: int = 100,
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        """List pull request reviews with fail-closed pagination truncation detection."""

        if type(pr_number) is not int or pr_number <= 0:
            raise ValueError(f"pr_number must be a positive integer: {pr_number!r}")
        prefix = self._repo_prefix(repo)
        reviews: list[dict[str, Any]] = []
        reached_terminal_page = False
        for page in range(1, max_pages + 1):
            path = f"{prefix}/pulls/{pr_number}/reviews?per_page={per_page}&page={page}"
            resp = self.request("GET", path)
            if not isinstance(resp.payload, list):
                raise GitHubAPIError("GET", path, 502, "pull reviews response was not a JSON array")
            page_items = resp.payload
            reviews.extend(item for item in page_items if isinstance(item, dict))
            if resp.has_next_page:
                has_more = True
            elif resp.has_link_header or page == max_pages:
                has_more = False
            else:
                has_more = len(page_items) >= per_page
            if not has_more:
                reached_terminal_page = True
                break
        if not reached_terminal_page:
            raise GitHubAPIError(
                "GET",
                f"{prefix}/pulls/{pr_number}/reviews",
                502,
                f"pull reviews listing exceeded max_pages={max_pages} pagination limit",
            )
        return reviews

    def list_issue_timeline(
        self, repo: str, pr_number: int, *, per_page: int = 100, max_pages: int = 20
    ) -> list[dict[str, Any]]:
        """List PR/issue timeline events with fail-closed pagination truncation detection."""
        if type(pr_number) is not int or pr_number <= 0:
            raise ValueError(f"pr_number must be a positive integer: {pr_number!r}")
        prefix = self._repo_prefix(repo)
        events: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            path = f"{prefix}/issues/{pr_number}/timeline?per_page={per_page}&page={page}"
            resp = self.request("GET", path)
            if not isinstance(resp.payload, list):
                raise GitHubAPIError("GET", path, 502, "issue timeline response was not a JSON array")
            events.extend(item for item in resp.payload if isinstance(item, dict))
            has_more = True if resp.has_next_page else (False if resp.has_link_header else len(resp.payload) >= per_page)
            if not has_more:
                return events
        raise GitHubAPIError("GET", f"{prefix}/issues/{pr_number}/timeline", 502, f"issue timeline exceeded max_pages={max_pages}")

    def get_workflow_run(
        self,
        repo: str,
        run_id: int,
    ) -> dict[str, Any]:
        """Fetch real GitHub Actions workflow run provenance (requires actions_read_enabled=True)."""

        if not self._actions_read_enabled:
            raise PermissionProfileError(
                "get_workflow_run requires actions_read_enabled=True (optional actions: read)"
            )
        if type(run_id) is not int or run_id <= 0:
            raise ValueError(f"run_id must be a positive integer: {run_id!r}")
        prefix = self._repo_prefix(repo)
        path = f"{prefix}/actions/runs/{run_id}"
        resp = self.request("GET", path)
        if not isinstance(resp.payload, dict):
            raise GitHubAPIError("GET", path, 502, "workflow run response was not a JSON object")
        return resp.payload

    def list_workflow_run_jobs(
        self,
        repo: str,
        run_id: int,
        *,
        per_page: int = 100,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        """List jobs for a GitHub Actions workflow run (requires actions_read_enabled=True)."""

        if not self._actions_read_enabled:
            raise PermissionProfileError(
                "list_workflow_run_jobs requires actions_read_enabled=True (optional actions: read)"
            )
        if type(run_id) is not int or run_id <= 0:
            raise ValueError(f"run_id must be a positive integer: {run_id!r}")
        prefix = self._repo_prefix(repo)
        jobs: list[dict[str, Any]] = []
        expected_total: int | None = None
        reached_terminal_page = False
        for page in range(1, max_pages + 1):
            path = f"{prefix}/actions/runs/{run_id}/jobs?per_page={per_page}&page={page}"
            resp = self.request("GET", path)
            if not isinstance(resp.payload, dict) or not isinstance(resp.payload.get("jobs"), list):
                raise GitHubAPIError("GET", path, 502, "workflow run jobs response missing jobs list")
            total_count = resp.payload.get("total_count")
            if type(total_count) is int and total_count >= 0:
                expected_total = (
                    total_count if expected_total is None else max(expected_total, total_count)
                )
            raw_jobs = resp.payload["jobs"]
            jobs.extend(item for item in raw_jobs if isinstance(item, dict))
            if resp.has_next_page or (expected_total is not None and len(jobs) < expected_total):
                has_more = True
            elif expected_total is not None and len(jobs) >= expected_total:
                has_more = False
            elif resp.has_link_header or page == max_pages:
                has_more = False
            else:
                has_more = len(raw_jobs) >= per_page
            if not has_more:
                reached_terminal_page = True
                break
        if not reached_terminal_page:
            raise GitHubAPIError(
                "GET",
                f"{prefix}/actions/runs/{run_id}/jobs",
                502,
                f"workflow run jobs listing exceeded max_pages={max_pages} pagination limit",
            )
        return jobs

    def get_publication_workflow_run(
        self,
        repo: str,
        run_id: int,
    ) -> dict[str, Any]:
        """Fetch workflow run and jobs in the schema required by ``audit_publication.attested()``."""

        run = dict(self.get_workflow_run(repo, run_id))
        run["publication_jobs"] = self.list_workflow_run_jobs(repo, run_id)
        return run

    def _assert_policy_read_allowed(self, slug: str, default_branch: str, *, max_bytes: int, repo_private: bool | None = None) -> None:
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_SINGLE_FILE_CONFIG_BYTES:
            raise ValueError("invalid max_bytes")
        known_branch, known_private = self._known_repo_meta(slug)
        pr_ops = self._profile.name == self._token_provider.config.profile.name == "active_pr_ops" and self._profile.allows_pr_ops
        privacy_ok = (self._allow_private_policy_read and pr_ops) or (repo_private is not True and known_private is False)
        if not self._allow_single_file_config_read or not _is_safe_default_branch_ref(default_branch) or known_branch != default_branch or not privacy_ok:
            raise PermissionProfileError(f"default-branch config read denied for {slug!r} ref={default_branch!r}")

    def _decode_policy_file_payload(self, pl: Any, expected_path: str, *, max_bytes: int) -> tuple[str, str]:
        max_b64 = ((max_bytes + 2) // 3) * 4 + (max_bytes // 40) + 1024
        if not isinstance(pl, Mapping) or pl.get("type") != "file" or pl.get("path") != expected_path or pl.get("encoding") != "base64" or not isinstance(content := pl.get("content"), str) or len(content) > max_b64 or (type(pl.get("size")) is int and not 0 <= pl["size"] <= max_bytes):
            raise ValueError(f"invalid or oversized default-branch {expected_path} payload")
        raw_sha = pl.get("sha")
        if raw_sha is not None and (not isinstance(raw_sha, str) or _SHA40_RE.fullmatch(raw_sha.strip()) is None):
            raise ValueError(f"invalid blob sha in default-branch {expected_path} payload")
        try:
            raw = base64.b64decode(content.encode("ascii"), validate=False)
            if len(raw) > max_bytes:
                raise ValueError(f"oversized default-branch {expected_path} payload")
            return raw.decode("utf-8"), (raw_sha.strip().lower() if raw_sha is not None else "")
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"invalid default-branch {expected_path} payload") from exc

    def get_default_branch_config_text(
        self, repo: str, default_branch: str, *, max_bytes: int = MAX_SINGLE_FILE_CONFIG_BYTES,
        repo_private: bool | None = None, halt_on_unauthorized: bool = True, allow_retry: bool = True,
    ) -> str:
        slug = self._allowlist.assert_allowed(repo)
        self._assert_policy_read_allowed(slug, default_branch, max_bytes=max_bytes, repo_private=repo_private)
        path = f"{self._repo_prefix(slug)}/contents/code-mower.yml?ref={quote(default_branch, safe='/')}"
        pl = self.request("GET", path, halt_on_not_found=False, halt_on_forbidden=False, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry).payload
        return self._decode_policy_file_payload(pl, "code-mower.yml", max_bytes=max_bytes)[0]

    def get_default_branch_policy_text(self, repo: str, default_branch: str, *, max_bytes: int = MAX_SINGLE_FILE_CONFIG_BYTES, repo_private: bool | None = None, halt_on_unauthorized: bool = True, allow_retry: bool = True) -> tuple[str, str, str] | None:
        """Read bounded default-branch policy text (``.code-mower/policy.yml`` then ``code-mower.yml``)."""
        slug = self._allowlist.assert_allowed(repo)
        self._assert_policy_read_allowed(slug, default_branch, max_bytes=max_bytes, repo_private=repo_private)
        prefix, ref_q = self._repo_prefix(slug), quote(default_branch, safe="/")
        for rel_path in ALLOWED_POLICY_CONTENT_PATHS:
            try:
                pl = self.request("GET", f"{prefix}/contents/{rel_path}?ref={ref_q}", halt_on_not_found=False, halt_on_forbidden=False, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry).payload
            except GitHubAPIError as exc:
                if exc.status == 404: continue  # noqa: E701
                raise
            text, blob_sha = self._decode_policy_file_payload(pl, rel_path, max_bytes=max_bytes)
            return text, rel_path, blob_sha
        return None
    def compare_commits_metadata(self, repo: str, base_sha: str, head_sha: str, *, repo_private: bool | None = None) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None:
        if not _SHA40_RE.match(str(base_sha or "")) or not _SHA40_RE.match(str(head_sha or "")):
            raise ValueError("base_sha and head_sha must be 40-char hex SHAs")
        if repo_private is True or self._known_repo_meta(self._allowlist.assert_allowed(repo))[1] is not False:
            return None
        data = self.request("GET", f"{self._repo_prefix(repo)}/compare/{base_sha.lower()}...{head_sha.lower()}", halt_on_not_found=False, halt_on_forbidden=False).payload
        if not isinstance(data, Mapping) or str(data.get("status") or "") not in {"ahead", "identical"} or not isinstance(files := data.get("files"), list) or len(files) >= _COMPARE_FILES_TRUNCATION_LIMIT:
            return None
        return (tuple(sorted({s for it in files if isinstance(it, Mapping) for k in ("filename", "previous_filename") if isinstance(v := it.get(k), str) and (s := v.strip())})), tuple(sorted({(p.strip(), f.strip()) for it in files if isinstance(it, Mapping) and str(it.get("status") or "").strip().lower() == "renamed" and isinstance(p := it.get("previous_filename"), str) and p.strip() and isinstance(f := it.get("filename"), str) and f.strip()})))

    def publish_commit_status_idempotent(
        self,
        repo: str,
        head_sha: str,
        *,
        state: str,
        description: str,
        context: str = GATE_STATUS_CONTEXT,
        target_url: str | None = None,
    ) -> StatusPublishResult:
        """Idempotently publish a bounded commit status under ADR #1146 addendum.

        Skips the POST write when the latest commit status for ``context`` on
        ``head_sha`` already carries the exact same ``(state, description, target_url)``.
        """

        self._profile.assert_mutation_allowed("post_bounded_status")
        self._token_provider.assert_not_halted(repo=repo if self._allowlist.contains(repo) else None)
        slug = self._allowlist.assert_allowed(repo)

        if not _SHA40_RE.match(str(head_sha or "")):
            raise ValueError(f"head_sha must be a 40-char hex SHA: {head_sha!r}")
        normalized_state = str(state or "").strip().lower()
        if normalized_state not in VALID_COMMIT_STATUS_STATES:
            raise ValueError(f"invalid commit status state: {state!r}")
        bounded_description = str(description or "").strip()[:_MAX_DESCRIPTION_CHARS]
        cleaned_context = str(context or "").strip()
        if cleaned_context not in self._allowed_status_contexts or cleaned_context not in ALLOWED_GATE_STATUS_CONTEXTS:
            allowed = ", ".join(sorted(self._allowed_status_contexts))
            raise PermissionProfileError(
                f"commit status context {context!r} is forbidden; "
                f"ADR #1146 authorizes only: {allowed}"
            )
        if self._repo_status_contexts is not None:
            expected_repo_ctx = self._repo_status_contexts.get(slug)
            if expected_repo_ctx is None or cleaned_context != expected_repo_ctx:
                raise PermissionProfileError(
                    f"commit status context {cleaned_context!r} violates single-writer policy for {slug}"
                )

        latest_matching = self.find_latest_commit_status_for_context(
            slug, head_sha, cleaned_context
        )
        expected_creator = self.status_creator_login
        if latest_matching is not None and expected_creator:
            creator_obj = latest_matching.get("creator")
            existing_creator = (
                str(creator_obj.get("login") or "").strip().lower()
                if isinstance(creator_obj, Mapping)
                else ""
            )
            same_creator = bool(existing_creator and existing_creator == expected_creator)
            same_state = str(latest_matching.get("state") or "").lower() == normalized_state
            same_desc = str(latest_matching.get("description") or "") == bounded_description
            existing_url = latest_matching.get("target_url") or None
            if (
                same_creator
                and same_state
                and same_desc
                and existing_url == (target_url or None)
            ):
                return StatusPublishResult(
                    repo=slug,
                    head_sha=head_sha,
                    context=cleaned_context,
                    state=normalized_state,
                    description=bounded_description,
                    action="skipped_unchanged",
                    target_url=target_url,
                )

        prefix = self._repo_prefix(slug)
        payload: dict[str, Any] = {
            "state": normalized_state,
            "context": cleaned_context,
            "description": bounded_description,
        }
        if target_url:
            payload["target_url"] = target_url
        resp = self.request("POST", f"{prefix}/statuses/{head_sha}", body=payload)
        if isinstance(resp.payload, Mapping):
            resp_creator = resp.payload.get("creator")
            if isinstance(resp_creator, Mapping):
                learned_login = str(resp_creator.get("login") or "").strip().lower()
                if learned_login:
                    with self._status_creator_lock:
                        if self._status_creator_login is None:
                            self._status_creator_login = learned_login
        return StatusPublishResult(
            repo=slug,
            head_sha=head_sha,
            context=cleaned_context,
            state=normalized_state,
            description=bounded_description,
            action="published",
            target_url=target_url,
        )


@dataclass(frozen=True)
class GitHubAppPrOpsClient:
    """Adapt live GitHub PR state and history to the PrOpsClient protocol."""

    client: GitHubAppClient

    @property
    def app_bot_login(self) -> str:
        return self.client.status_creator_login or ""

    def get_pr_state(self, repo: str, pr_number: int) -> Mapping[str, Any]:
        return self.client.get_pull_request(repo, pr_number) or {}

    def add_labels(self, repo: str, pr_number: int, labels: Sequence[str]) -> list[dict[str, Any]]:
        return self.client.add_issue_labels(repo, pr_number, labels)

    def remove_label(self, repo: str, pr_number: int, label: str) -> Any:
        try:
            return self.client.remove_issue_label(repo, pr_number, label)
        except GitHubAPIError as exc:
            if exc.status != 404:
                raise

    def post_comment(self, repo: str, pr_number: int, body: str) -> dict[str, Any]:
        return self.client.post_managed_issue_comment(repo, pr_number, body)

    def list_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return self.client.list_issue_comments(repo, pr_number)

    def list_events(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return self.client.list_issue_timeline(repo, pr_number)
