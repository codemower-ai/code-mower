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

MAX_WEBHOOK_BYTES = 1_048_576  # 1 MiB
_SIGNATURE_PREFIX = "sha256="
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")

SUPPORTED_RECONCILE_EVENTS: frozenset[str] = frozenset(
    {
        "pull_request",
        "pull_request_review",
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
    previous_head_sha: str | None = None
    previous_base_ref: str | None = None
    label_name: str | None = None
    sender_login: str | None = None
    event_updated_at: str | None = None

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
            "previous_head_sha": self.previous_head_sha,
            "previous_base_ref": self.previous_base_ref,
            "label_name": self.label_name,
            "sender_login": self.sender_login,
            "event_updated_at": self.event_updated_at,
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

    sender_obj = payload.get("sender")
    sender_login = raw_s[:256] if isinstance(sender_obj, Mapping) and isinstance(sender_obj.get("login"), str) and (raw_s := sender_obj["login"].strip()) else None
    pr_number: int | None = None
    head_sha: str | None = None
    previous_head_sha: str | None = None
    previous_base_ref: str | None = None
    label_name: str | None = None
    event_updated_at: str | None = None
    removed_repos: list[str] = []

    if event_type in {"pull_request", "pull_request_review"}:
        pr_obj = payload.get("pull_request")
        if isinstance(pr_obj, Mapping):
            pr_number = _positive_int_or_none(pr_obj.get("number"))
            head_obj = pr_obj.get("head")
            if isinstance(head_obj, Mapping):
                head_sha = _sha_or_none(head_obj.get("sha"))
            if event_type == "pull_request" and isinstance(pr_obj.get("updated_at"), str) and (raw_u := pr_obj["updated_at"].strip()):
                event_updated_at = raw_u[:64]
        if event_type == "pull_request":
            if action == "synchronize":
                previous_head_sha = _sha_or_none(payload.get("before"))
            elif action == "edited":
                ch = payload.get("changes")
                ref_ch = (ch.get("base") or {}).get("ref") if isinstance(ch, Mapping) and isinstance(ch.get("base"), Mapping) else None
                if isinstance(ref_ch, Mapping) and isinstance(ref_ch.get("from"), str) and (raw_pb := ref_ch["from"].strip()):
                    previous_base_ref = raw_pb[:256]
            lbl = payload.get("label")
            if isinstance(lbl, Mapping) and isinstance(lbl.get("name"), str) and (raw_lbl := lbl["name"].strip()):
                label_name = raw_lbl[:256]
    elif event_type == "issue_comment":
        issue_obj = payload.get("issue")
        if isinstance(issue_obj, Mapping) and isinstance(issue_obj.get("pull_request"), Mapping):
            pr_number = _positive_int_or_none(issue_obj.get("number"))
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
    elif event_type == "installation_repositories":
        raw_removed = payload.get("repositories_removed")
        if isinstance(raw_removed, list):
            for entry in raw_removed:
                if isinstance(entry, Mapping):
                    slug = str(entry.get("full_name") or "").strip().lower()
                    if slug:
                        removed_repos.append(slug)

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
        previous_head_sha=previous_head_sha,
        previous_base_ref=previous_base_ref,
        label_name=label_name,
        sender_login=sender_login,
        event_updated_at=event_updated_at,
    )
