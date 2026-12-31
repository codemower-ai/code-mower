"""GitHub App webhook signature verification and metadata-only event parsing.

Webhook payloads are untrusted acceleration hints, never the sole source of
truth. This module verifies ``X-Hub-Signature-256`` using constant-time HMAC
comparison, bounds payload size, and extracts only structured routing metadata
(never diffs, patches, or raw comment bodies).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .gate_events import _is_valid_account_login, sanitize_pr_title
from .profiles import is_valid_repo_slug

MAX_WEBHOOK_BYTES = 1_048_576  # 1 MiB
_SIGNATURE_PREFIX = "sha256="
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")

SUPPORTED_RECONCILE_EVENTS: frozenset[str] = frozenset(
    {
        "pull_request",
        "pull_request_review",
        "issues",
        "issue_comment",
        "check_run",
        "check_suite",
        "workflow_run",
        "status",
    }
)
INSTALLATION_LIFECYCLE_EVENTS: frozenset[str] = frozenset(
    {
        "installation",
        "installation_repositories",
    }
)
POLICY_INVALIDATION_EVENTS: frozenset[str] = frozenset({"push"})
POLICY_CONFIG_PATHS: frozenset[str] = frozenset({".code-mower/policy.yml"})
_GITHUB_PUSH_COMMITS_TRUNCATION_LIMIT = 20


class WebhookVerificationError(ValueError):
    """Raised when a webhook fails HMAC-SHA256 signature verification."""


class WebhookPayloadError(ValueError):
    """Raised when a webhook payload is oversized, malformed, or missing routing headers."""


def _utc_iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _header(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value).strip()
    return ""


def compute_webhook_signature(raw_body: bytes, secret: str) -> str:
    """Compute the ``sha256=<hex>`` HMAC signature for a raw webhook payload."""

    if not isinstance(secret, str) or not secret:
        raise WebhookVerificationError("webhook secret must be configured and non-empty")
    if not isinstance(raw_body, (bytes, bytearray)):
        raise WebhookVerificationError("webhook raw body must be bytes")
    digest = hmac.new(secret.encode("utf-8"), bytes(raw_body), hashlib.sha256).hexdigest()
    return f"{_SIGNATURE_PREFIX}{digest}"


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
) -> bool:
    """Constant-time verification of GitHub's ``X-Hub-Signature-256`` header."""

    if not isinstance(secret, str) or not secret:
        return False
    if not isinstance(raw_body, (bytes, bytearray)):
        return False
    header_val = str(signature_header or "").strip()
    if not header_val.startswith(_SIGNATURE_PREFIX):
        return False
    provided_hex = header_val[len(_SIGNATURE_PREFIX) :]
    if not _HEX64_RE.match(provided_hex):
        return False
    expected = compute_webhook_signature(bytes(raw_body), secret)
    return hmac.compare_digest(expected, header_val)


@dataclass(frozen=True)
class WebhookRepositoryRef:
    """Metadata-only repository reference extracted from installation webhooks."""

    repo_id: int
    full_name: str
    default_branch: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.repo_id,
            "full_name": self.full_name,
            **({"default_branch": self.default_branch} if self.default_branch else {}),
        }


@dataclass(frozen=True)
class WebhookEvent:
    """Metadata-only parsed GitHub webhook delivery."""

    delivery_id: str
    event_type: str
    action: str
    repo_full_name: str | None
    repo_id: int | None
    pr_number: int | None
    head_sha: str | None
    installation_id: int | None
    received_at: str
    removed_repositories: tuple[str, ...] = ()
    added_repositories: tuple[str, ...] = ()
    previous_head_sha: str = ""
    previous_base_ref: str = ""
    label_name: str = ""
    sender_login: str = ""
    issue_number: int | None = None
    push_ref: str = ""
    default_branch: str = ""
    push_touches_policy: bool = False
    status_context: str = ""
    check_run_name: str = ""
    check_run_status: str = ""
    check_run_app_slug: str = ""
    pr_merged: bool | None = None
    pr_event_at: str = ""
    pr_title: str | None = None
    pr_builder_labels: tuple[str, ...] = ()
    removed_repository_refs: tuple[WebhookRepositoryRef, ...] = ()
    added_repository_refs: tuple[WebhookRepositoryRef, ...] = ()
    account_login: str = ""
    account_type: str = ""

    @property
    def is_installation_revocation_signal(self) -> bool:
        if self.event_type == "installation" and self.action in {"deleted", "suspend"}:
            return True
        if self.event_type == "installation_repositories" and self.action == "removed":
            return bool(self.removed_repositories)
        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "delivery_id": self.delivery_id,
            "event_type": self.event_type,
            "action": self.action,
            "repo_full_name": self.repo_full_name,
            "repo_id": self.repo_id,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "installation_id": self.installation_id,
            "received_at": self.received_at,
            "removed_repositories": list(self.removed_repositories),
            "added_repositories": list(self.added_repositories),
            "removed_repository_refs": [r.to_dict() for r in self.removed_repository_refs],
            "added_repository_refs": [r.to_dict() for r in self.added_repository_refs],
            "account_login": self.account_login,
            "account_type": self.account_type,
            "previous_head_sha": self.previous_head_sha,
            "previous_base_ref": self.previous_base_ref,
            "label_name": self.label_name,
            "sender_login": self.sender_login,
            "issue_number": self.issue_number,
            "push_ref": self.push_ref,
            "default_branch": self.default_branch,
            "push_touches_policy": self.push_touches_policy,
            "status_context": self.status_context,
            "check_run_name": self.check_run_name,
            "check_run_status": self.check_run_status,
            "check_run_app_slug": self.check_run_app_slug,
            "pr_merged": self.pr_merged,
            "pr_event_at": self.pr_event_at,
            "pr_title": self.pr_title,
            "pr_builder_labels": list(self.pr_builder_labels),
        }


def _positive_int_or_none(value: Any) -> int | None:
    if type(value) is int and value > 0:
        return value
    return None


def _sha_or_none(value: Any) -> str | None:
    text = str(value or "").strip()
    if _SHA40_RE.match(text):
        return text.lower()
    return None


def _normalize_repo_relpath(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    norm = raw.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/").lower() or None


def _commit_touches_policy(entry: Mapping[str, Any]) -> bool:
    for key in ("added", "modified", "removed"):
        files = entry.get(key)
        if not isinstance(files, list):
            return True
        if any((p := _normalize_repo_relpath(raw)) is None or p in POLICY_CONFIG_PATHS for raw in files):
            return True
    return False


def _push_may_touch_policy(payload: Mapping[str, Any]) -> bool:
    """Return True if a push payload touches a policy file or cannot prove otherwise (fail closed)."""
    if payload.get("forced") is True or payload.get("deleted") is True or payload.get("truncated") is True:
        return True
    commits = payload.get("commits")
    if not isinstance(commits, list) or not commits or len(commits) >= _GITHUB_PUSH_COMMITS_TRUNCATION_LIMIT:
        return True
    if any(not isinstance(e, Mapping) or _commit_touches_policy(e) for e in commits):
        return True
    hc = payload.get("head_commit")
    return hc is not None and (not isinstance(hc, Mapping) or _commit_touches_policy(hc))


def _single_pr_number_or_none(pull_requests: Any) -> int | None:
    if not isinstance(pull_requests, list):
        return None
    numbers = {
        num
        for item in pull_requests
        if isinstance(item, Mapping)
        and (num := _positive_int_or_none(item.get("number"))) is not None
    }
    return next(iter(numbers)) if len(numbers) == 1 else None


def parse_webhook_event(
    headers: Mapping[str, str],
    raw_body: bytes,
    *,
    secret: str,
    now: float | None = None,
    max_bytes: int = MAX_WEBHOOK_BYTES,
) -> WebhookEvent:
    """Verify HMAC-SHA256 signature and parse bounded routing metadata from a GitHub webhook."""

    if not isinstance(raw_body, (bytes, bytearray)):
        raise WebhookPayloadError("webhook body must be bytes")
    body_bytes = bytes(raw_body)
    if len(body_bytes) > max_bytes:
        raise WebhookPayloadError(f"webhook payload exceeds {max_bytes}-byte limit")

    signature = _header(headers, "X-Hub-Signature-256")
    if not verify_webhook_signature(body_bytes, signature, secret):
        raise WebhookVerificationError("invalid or missing X-Hub-Signature-256 signature")

    delivery_id = _header(headers, "X-GitHub-Delivery")
    event_type = _header(headers, "X-GitHub-Event").lower()
    if not delivery_id:
        raise WebhookPayloadError("missing required X-GitHub-Delivery header")
    if not event_type:
        raise WebhookPayloadError("missing required X-GitHub-Event header")

    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WebhookPayloadError("webhook payload is not valid UTF-8 JSON") from exc

    if not isinstance(payload, dict):
        raise WebhookPayloadError("webhook payload must be a JSON object")

    action = str(payload.get("action") or "").strip().lower()

    def metadata(limit: int, *keys: str) -> str:
        value: Any = payload
        for key in keys:
            value = value.get(key) if isinstance(value, Mapping) else None
        return value if isinstance(value, str) and len(value) <= limit and value.isprintable() else ""

    repo_obj = payload.get("repository")
    repo_full_name: str | None = None
    repo_id: int | None = None
    if isinstance(repo_obj, Mapping):
        raw_full_name = str(repo_obj.get("full_name") or "").strip().lower()
        if raw_full_name:
            repo_full_name = raw_full_name
        repo_id = _positive_int_or_none(repo_obj.get("id"))

    installation_obj = payload.get("installation")
    installation_id: int | None = None
    if isinstance(installation_obj, Mapping):
        installation_id = _positive_int_or_none(installation_obj.get("id"))

    pr_number: int | None = None
    issue_number: int | None = None
    head_sha: str | None = None
    removed_repos: list[str] = []
    added_repos: list[str] = []
    removed_repo_refs: dict[tuple[int, str], WebhookRepositoryRef] = {}
    added_repo_refs: dict[tuple[int, str], WebhookRepositoryRef] = {}
    push_ref = ""
    default_branch = metadata(200, "repository", "default_branch")
    raw_account_login = (
        metadata(64, "installation", "account", "login")
        or metadata(64, "repository", "owner", "login")
        or metadata(64, "organization", "login")
    ).strip()
    account_login = raw_account_login if _is_valid_account_login(raw_account_login) else ""
    raw_account_type = (
        metadata(32, "installation", "account", "type")
        or metadata(32, "repository", "owner", "type")
    ).strip().lower()
    account_type = "User" if raw_account_type == "user" else ("Organization" if raw_account_type == "organization" else "")
    push_touches_policy = False
    pr_merged: bool | None = None
    pr_event_at = ""
    pr_title: str | None = None
    pr_builder_labels: tuple[str, ...] = ()

    if event_type in {"pull_request", "pull_request_review"}:
        pr_obj = payload.get("pull_request")
        if isinstance(pr_obj, Mapping):
            pr_number = _positive_int_or_none(pr_obj.get("number"))
            if event_type == "pull_request":
                raw_merged = pr_obj.get("merged")
                pr_merged = raw_merged if type(raw_merged) is bool else None
                ts_keys = ("merged_at", "closed_at", "updated_at") if (action == "closed" and pr_merged is True) else (("closed_at", "updated_at") if action == "closed" else (("created_at", "updated_at") if action == "opened" else ("updated_at",)))
                pr_event_at = next((v for k in ts_keys if (v := metadata(64, "pull_request", k))), "")
                pr_title = sanitize_pr_title(pr_obj.get("title"))
                raw_labels = pr_obj.get("labels")
                if isinstance(raw_labels, list):
                    pr_builder_labels = tuple(
                        name
                        for item in raw_labels[:50]
                        if isinstance(item, Mapping)
                        and isinstance(raw_name := item.get("name"), str)
                        and len(name := raw_name.strip()) <= 64
                        and name.lower().startswith("builder:")
                        and name.isprintable()
                    )
            head_obj = pr_obj.get("head")
            if isinstance(head_obj, Mapping):
                head_sha = _sha_or_none(head_obj.get("sha"))
    elif event_type in {"issues", "issue_comment"}:
        issue_obj = payload.get("issue")
        if isinstance(issue_obj, Mapping):
            issue_number = _positive_int_or_none(issue_obj.get("number"))
            if isinstance(issue_obj.get("pull_request"), Mapping):
                pr_number = issue_number
    elif event_type in {"check_run", "check_suite", "workflow_run"}:
        commit_obj = payload.get(event_type)
        if isinstance(commit_obj, Mapping):
            head_sha = _sha_or_none(commit_obj.get("head_sha"))
            # Route commit-level events through commit-SHA reconciliation (pr_number=None)
            # so execute_task reconciles ALL open PRs pointing at head_sha instead of only
            # pull_requests[0]. Fall back to a PR number only when head_sha is absent and
            # a single unambiguous PR is referenced.
            if head_sha is None:
                pr_number = _single_pr_number_or_none(commit_obj.get("pull_requests"))
    elif event_type == "status":
        head_sha = _sha_or_none(payload.get("sha"))
    elif event_type == "push":
        push_ref = metadata(256, "ref")
        push_touches_policy = _push_may_touch_policy(payload)
    elif event_type == "installation_repositories" or (event_type == "installation" and action == "created"):
        targets = (
            (("repositories_removed", removed_repos, removed_repo_refs), ("repositories_added", added_repos, added_repo_refs))
            if event_type == "installation_repositories"
            else (("repositories", added_repos, added_repo_refs),)
        )
        for key, slug_target, ref_target in targets:
            for entry in (payload.get(key) if isinstance(payload.get(key), list) else ()):
                if not isinstance(entry, Mapping):
                    continue
                if slug := str(entry.get("full_name") or "").strip().lower():
                    slug_target.append(slug)
                    rid = _positive_int_or_none(entry.get("id"))
                    if rid is not None and is_valid_repo_slug(slug):
                        raw_db = entry.get("default_branch")
                        entry_db = raw_db.strip() if isinstance(raw_db, str) and len(raw_db.strip()) <= 200 and raw_db.isprintable() else ""
                        prev = ref_target.get((rid, slug))
                        if prev is None or (entry_db and not prev.default_branch):
                            ref_target[(rid, slug)] = WebhookRepositoryRef(repo_id=rid, full_name=slug, default_branch=entry_db)

    received_ts = time.time() if now is None else float(now)
    return WebhookEvent(
        delivery_id=delivery_id,
        event_type=event_type,
        action=action,
        repo_full_name=repo_full_name,
        repo_id=repo_id,
        pr_number=pr_number,
        head_sha=head_sha,
        installation_id=installation_id,
        received_at=_utc_iso(received_ts),
        removed_repositories=tuple(sorted(set(removed_repos))),
        added_repositories=tuple(sorted(set(added_repos))),
        removed_repository_refs=tuple(removed_repo_refs[k] for k in sorted(removed_repo_refs)),
        added_repository_refs=tuple(added_repo_refs[k] for k in sorted(added_repo_refs)),
        account_login=account_login,
        account_type=account_type,
        previous_head_sha=(_sha_or_none(metadata(40, "before")) or "") if event_type == "pull_request" and action == "synchronize" else "",
        previous_base_ref=metadata(256, "changes", "base", "ref", "from") if event_type == "pull_request" and action == "edited" else "",
        label_name=metadata(128, "label", "name"),
        sender_login=metadata(64, "sender", "login"),
        issue_number=issue_number,
        push_ref=push_ref,
        default_branch=default_branch,
        push_touches_policy=push_touches_policy,
        status_context=metadata(256, "context") if event_type == "status" else "",
        check_run_name=metadata(256, "check_run", "name") if event_type == "check_run" else "",
        check_run_status=metadata(32, "check_run", "status").strip().lower() if event_type == "check_run" else "",
        check_run_app_slug=metadata(64, "check_run", "app", "slug").strip().lower() if event_type == "check_run" else "",
        pr_merged=pr_merged,
        pr_event_at=pr_event_at,
        pr_title=pr_title,
        pr_builder_labels=pr_builder_labels,
    )
