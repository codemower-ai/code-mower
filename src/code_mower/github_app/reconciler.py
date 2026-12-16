"""Polling-first deterministic reconciliation with webhook acceleration.

Design guarantees (ADR #1146 & Operator contract v1 #1101):
1. **Polling-first source of truth:** Periodic polling sweeps list open PRs for
   allowlisted repositories using conditional GETs (ETag / 304) and evaluate
   live GitHub metadata, so duplicate, reordered, delayed, or missing webhooks
   always converge cleanly.
2. **Strict separation of webhook deduplication and evaluation serialization:**
   - ``DeliveryDeduplicator`` suppresses exact webhook redeliveries keyed on
     ``X-GitHub-Delivery``.
   - ``EvaluationCoordinator`` serializes concurrent evaluations keyed on
     ``(repo_id_or_slug, pr_number, head_sha)`` with a **fresh-state latch**
     so reviewer completions or policy changes arriving for the same
     ``head_sha`` are NEVER suppressed.
3. **DB-free by default:** All state lives in memory unless an operator opts in
   to a lightweight metadata-only JSON checkpoint file.
4. **Fail-closed authority:** Strictly enforces the repository allowlist,
   profile posture (``shadow`` vs ``active``), exact-``HEAD`` binding, and
   immediate halt on installation revocation/401/403.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

from .. import audit_publication, pr_budget, vendor_families
from ..participants import ALIASES as PARTICIPANT_ALIASES
from ..provider_registry import REFERENCE_PROVIDERS
from . import policy_parity
from .auth import (
    GitHubAppAuthError,
    GitHubAppRateLimitError,
    InstallationPermissionError,
    InstallationRevokedError,
    MutationsHaltedError,
    OwnerActionDiagnostic,
    RepositoryNotAllowedError,
    normalize_repo_slug,
)
from .client import GitHubAPIError, GitHubAppClient, GitHubAppPrOpsClient, RateLimitExceededError, StatusPublishResult
from .pr_ops_parity import SUPPORTED_PR_OPS_ACTIONS, PrOpsPlan, is_managed_pr_ops_label, lib as pr_ops_lib, lineage_core as pr_ops_lineage, p2_bridge, pr_ops as pr_ops_mod, reconcile_cloud_gate_pr_ops
from .dispatcher import (
    DispatchReceipt,
    HttpCallbackTaskDispatcher,
    InlineTaskDispatcher,
    ReconciliationTask,
    TaskDispatcher,
    TaskDispatchError,
)
from .profiles import (
    ALLOWED_GATE_STATUS_CONTEXTS,
    GATE_STATUS_CONTEXT,
    REPO_PUBLISH_MODES,
    PermissionProfileError,
    validate_shadow_status_context,
)
from .webhook import (
    INSTALLATION_LIFECYCLE_EVENTS,
    SUPPORTED_RECONCILE_EVENTS,
    WebhookEvent,
    parse_webhook_event,
)

DEFAULT_DELIVERY_TTL_SECONDS = 86_400
DEFAULT_MAX_DELIVERIES = 10_000
DEFAULT_MAX_CHECKPOINT_PR_ENTRIES = 10_000
MAX_HEAD_RACE_RETRIES = 3
ESTIMATED_REQUESTS_PER_PR = 8
DEFAULT_INSTALLATION_HOURLY_LIMIT = 5000
POLL_QUOTA_BUDGET_RATIO = 0.70
POLL_WEBHOOK_RESERVE_RATIO = 0.15
DEFAULT_SETTLED_PR_REFRESH_TTL_SECONDS = 300.0
MAX_ADAPTIVE_POLL_INTERVAL_SECONDS = 1800
AUDIT_STATUS_PREFIX = "code-mower/audit/"
DEFAULT_TRUSTED_AUDIT_AUTHORS: frozenset[str] = frozenset(
    {
        "github-actions[bot]",
        "codex-audit-bot",
        "codex-audit-bot[bot]",
        "claude-audit-bot",
        "claude-audit-bot[bot]",
    }
)
# Empty by default so PR-branch workflows (running as github-actions / github-actions[bot])
# can NEVER forge code-mower/audit/<lane> commit statuses or check-runs. By default ONLY
# attested CODE_MOWER_AUDIT_PUBLICATION comments (when actions: read is opted in) or
# dedicated non-github-actions reviewer Apps configured explicitly are accepted.
DEFAULT_TRUSTED_AUDIT_APP_SLUGS: tuple[str, ...] = ()
DEFAULT_TRUSTED_AUDIT_CREATORS: tuple[str, ...] = ()
FORBIDDEN_TRUSTED_AUDIT_APP_SLUGS: frozenset[str] = frozenset(
    {"github-actions", "github-actions[bot]"}
)
FORBIDDEN_TRUSTED_AUDIT_CREATORS: frozenset[str] = frozenset(
    {"github-actions", "github-actions[bot]"}
)
DEFAULT_PROTECTED_PATH_PREFIXES: tuple[str, ...] = (
    ".github/workflows/",
    ".github/CODEOWNERS",
    "CODEOWNERS",
    ".code-mower/",
)
DEFAULT_GATE_OVERRIDE_LABEL = "gate:override"
_OWNER_HOLD_LABELS: frozenset[str] = frozenset({"needs-owner", "owner-sitting"})
_GATE_STATUS_CHECK_RE = re.compile(r"^(?:[a-z0-9_-]+(?:\s+[a-z0-9_-]+){0,4}\s*/\s*)?publish code mower gate status$")
_PR_OPS_CHECK_RE = re.compile(r"^(?:[a-z0-9_-]+(?:\s+[a-z0-9_-]+){0,4}\s*/\s*)?reconcile code mower pr ops$")
_LOCAL_AUDIT_REQUEST_CHECK_RE = re.compile(
    r"^(?:(?:code-mower-)?local-audit-request(?:\s*/\s*request)?|code mower local audit request(?:\s*/\s*request)?|request)$"
)
_THIN_GATE_WORKFLOW_RE = re.compile(r"^\.github/workflows/code-mower\.ya?ml$")
_PR_OPS_WORKFLOW_RE = re.compile(r"^\.github/workflows/code-mower-pr-ops\.ya?ml$")
_LOCAL_AUDIT_REQUEST_WORKFLOW_RE = re.compile(r"^\.github/workflows/local-audit-request\.ya?ml$")
_INTERNAL_HOUSEKEEPING_CHECK_RE = re.compile(
    r"^(?:(?:codex|claude|devin|cursor|gitar|gemini|antigravity|grok|hermes|muse|aider|coderabbit)-(?:clear-stale|audit-labeler)"
    r"|clear-stale(?:-on-push)?|audit-label(?:-cleanup|er)?|gate-health|code-mower-gate-health(?:\s*/\s*health)?"
    r"|antigravity-shadow(?:-audit)?|prepare shadow audit|shadow audit \(antigravity\)"
    # code-mower-agent-pr-labeler.yml names its job "label", local-audit-request.yml names its job "request", and thin gate callers name their resolver "resolve"; unverified passing checks fail closed while verified non-housekeeping workflows pass.
    r"|(?:code-mower-)?agent-pr-labeler(?:\s*/\s*label)?|code mower agent pr labeler(?:\s*/\s*label)?|label|resolve"
    r"|(?:code-mower-)?local-audit-request(?:\s*/\s*request)?|code mower local audit request(?:\s*/\s*request)?|request"
    r"|(?:[a-z0-9_-]+(?:\s+[a-z0-9_-]+){0,4}\s*/\s*)?publish code mower gate status"
    r"|(?:[a-z0-9_-]+(?:\s+[a-z0-9_-]+){0,4}\s*/\s*)?reconcile code mower pr ops)$"
)
_INTERNAL_HOUSEKEEPING_WORKFLOW_RE = re.compile(
    r"^\.github/workflows/(?:(?:[a-z0-9-]+-)?(?:clear-stale|audit-labeler|audit-label-cleanup)|code-mower(?:-(?:gate(?:-health)?|agent-pr-labeler|pr-ops))?|agent-pr-labeler|antigravity-shadow-audit|local-audit-request)\.ya?ml$"
)
_PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE = re.compile(r"^\.github/workflows/(?:code-mower-)?agent-pr-labeler\.ya?ml$")
_ACTIONS_RUN_URL_RE = re.compile(
    r"^https://github\.com/([^/\s]+/[^/\s]+)/actions/runs/([1-9][0-9]*)(?:/|$)",
    re.IGNORECASE,
)


def _extract_actions_run_id(run: Mapping[str, Any], slug: str) -> int | None:
    raw_url = str(run.get("details_url") or run.get("html_url") or "").strip()
    match = _ACTIONS_RUN_URL_RE.match(raw_url)
    if not match or match.group(1).lower() != slug.lower():
        return None
    return int(match.group(2))


def _is_internal_code_mower_check(
    name: str, *, app_slug: str | None = None, is_check_run: bool = True,
    verified_workflow_path: str | None = None,
) -> bool:
    cleaned = str(name or "").strip()
    lowered = cleaned.lower()
    if lowered in ALLOWED_GATE_STATUS_CONTEXTS or lowered.startswith(AUDIT_STATUS_PREFIX):
        return True
    if not is_check_run:
        return False
    if audit_publication.RECEIPT.fullmatch(cleaned) is not None:
        return True
    if str(app_slug or "").strip().lower() != "github-actions":
        return False
    if _INTERNAL_HOUSEKEEPING_CHECK_RE.fullmatch(lowered) is None or verified_workflow_path is None:
        return False
    wf_lower = verified_workflow_path.strip().lower()
    if lowered == "resolve" or _GATE_STATUS_CHECK_RE.fullmatch(lowered) is not None:
        return wf_lower in {".github/workflows/code-mower.yml", ".github/workflows/code-mower.yaml", ".github/workflows/code-mower-gate.yml", ".github/workflows/code-mower-gate.yaml"}
    if _LOCAL_AUDIT_REQUEST_WORKFLOW_RE.fullmatch(wf_lower) is not None or _LOCAL_AUDIT_REQUEST_CHECK_RE.fullmatch(lowered) is not None:
        return (
            _LOCAL_AUDIT_REQUEST_WORKFLOW_RE.fullmatch(wf_lower) is not None
            and _LOCAL_AUDIT_REQUEST_CHECK_RE.fullmatch(lowered) is not None
        )
    if _PR_OPS_WORKFLOW_RE.fullmatch(wf_lower) is not None:
        return _PR_OPS_CHECK_RE.fullmatch(lowered) is not None
    if _THIN_GATE_WORKFLOW_RE.fullmatch(wf_lower) is not None or _PR_OPS_CHECK_RE.fullmatch(lowered) is not None:
        return False
    return _INTERNAL_HOUSEKEEPING_WORKFLOW_RE.fullmatch(wf_lower) is not None
RECOGNIZED_BUILDER_LANES: frozenset[str] = frozenset(
    {
        "human",
        "claude",
        "codex",
        "devin",
        "cursor",
        "antigravity",
        "gemini",
        "grok",
        "hermes",
        "muse",
        "aider",
    }
)


def _build_canonical_lane_aliases() -> dict[str, str]:
    """Derive canonical provider/lane aliases from vendor_families + provider_registry + participants."""

    aliases = vendor_families.reconciler_lane_aliases(REFERENCE_PROVIDERS)
    for alias_key, target in PARTICIPANT_ALIASES.items():
        norm_key = vendor_families.normalize_vendor_token(alias_key)
        norm_target = vendor_families.normalize_vendor_token(target)
        canonical = aliases.get(norm_target, norm_target)
        if norm_key and norm_key != canonical:
            aliases.setdefault(norm_key, canonical)
    return aliases


_AUDIT_LANE_ALIASES: Mapping[str, str] = _build_canonical_lane_aliases()
_CANONICAL_LANE_SUFFIXES: tuple[str, ...] = ("-cli", "-audit", "-review", "-build", "-code")
_AUDIT_RUN_MARKER_RE = re.compile(
    r"<!--\s*CODE_MOWER_AUDIT_RUN:\s*run_id=([1-9][0-9]*)\s+"
    r"comment_id=([1-9][0-9]*)\s+body_sha256=([0-9a-f]{64})\s*-->"
)
_PUBLICATION_WORKFLOW_LINE_RE = re.compile(
    r"Publication workflow:\s*`"
    + re.escape(audit_publication.WORKFLOW)
    + r"`\s*at\s*`([0-9a-f]{40})`"
)
_MAX_PUBLICATION_RUNS_PER_PR = 5
_MAX_WORKFLOW_META_CACHE_ENTRIES = 4096
_WORKFLOW_META_404_TTL_SECONDS = 60.0
GITHUB_PULL_FILES_API_CAP = 3000
NON_TERMINAL_CHECK_STATUSES = frozenset({"queued", "requested", "waiting", "pending", "in_progress"})
PASSING_CHECK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
FAILING_CHECK_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
)


def _utc_iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


_FATAL_AUTH_ERRORS = (
    InstallationRevokedError,
    InstallationPermissionError,
    MutationsHaltedError,
    RepositoryNotAllowedError,
)


def _transient_error_label(exc: GitHubAPIError | GitHubAppAuthError) -> str:
    if isinstance(exc, GitHubAPIError):
        return f"HTTP {exc.status}"
    if isinstance(exc, GitHubAppRateLimitError):
        return f"HTTP {exc.http_status}"
    return "auth_unavailable"


class DeliveryDeduplicator:
    """Bounded TTL cache suppressing exact webhook redeliveries by X-GitHub-Delivery."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_DELIVERIES,
        ttl_seconds: int = DEFAULT_DELIVERY_TTL_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._ttl_seconds = max(1, int(ttl_seconds))
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._seen: OrderedDict[str, float] = OrderedDict()

    def _evict_expired_locked(self, now: float) -> None:
        cutoff = now - self._ttl_seconds
        while self._seen:
            oldest_key, oldest_ts = next(iter(self._seen.items()))
            if oldest_ts > cutoff:
                break
            self._seen.popitem(last=False)

    def check_and_record(self, delivery_id: str) -> bool:
        """Return True if ``delivery_id`` was already seen within TTL; else record and return False.

        Preserves strict chronological insertion ordering so ``_evict_expired_locked``
        always evicts expired delivery IDs accurately on TTL boundary.
        """

        cleaned = str(delivery_id or "").strip()
        if not cleaned:
            return False
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            if cleaned in self._seen:
                return True
            self._seen[cleaned] = now
            while len(self._seen) > self._max_entries:
                self._seen.popitem(last=False)
            return False

    def forget(self, delivery_id: str) -> None:
        """Remove a delivery ID (used when dispatch fails so retries are not dropped)."""

        cleaned = str(delivery_id or "").strip()
        if not cleaned:
            return
        with self._lock:
            self._seen.pop(cleaned, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


EvaluationKey = tuple[str, int, str]


@dataclass
class _LatchSlot:
    dirty: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    last_result: Any = None
    last_error: BaseException | None = None


class EvaluationCoordinator:
    """Serialize evaluations per ``(repo_id, pr_number, head_sha)`` with a fresh-state latch.

    When a second trigger arrives while an evaluation for the same key is
    in-flight (for example a reviewer completion or policy label update on the
    same ``head_sha``), the latch sets ``dirty = True`` so the runner performs
    one fresh re-evaluation immediately after the current pass finishes rather
    than dropping or suppressing the update.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[EvaluationKey, _LatchSlot] = {}

    def run(
        self,
        key: EvaluationKey,
        fn: Callable[[], Any],
    ) -> tuple[Any, int, bool]:
        """Run ``fn`` serialized for ``key``.

        Returns ``(result, passes_executed, coalesced_into_inflight)``.
        """

        with self._lock:
            existing = self._active.get(key)
            if existing is not None:
                existing.dirty = True
                wait_slot = existing
            else:
                wait_slot = None
                slot = _LatchSlot()
                self._active[key] = slot

        if wait_slot is not None:
            wait_slot.done.wait()
            if wait_slot.last_error is not None:
                raise wait_slot.last_error
            return wait_slot.last_result, 0, True

        passes = 0
        try:
            while True:
                passes += 1
                result = fn()
                with self._lock:
                    slot.last_result = result
                    if slot.dirty:
                        slot.dirty = False
                        continue
                    self._active.pop(key, None)
                    slot.done.set()
                    return result, passes, False
        except BaseException as exc:
            with self._lock:
                slot.last_error = exc
                self._active.pop(key, None)
                slot.done.set()
            raise


@dataclass
class ReconciliationCheckpoint:
    """Stateless in-memory reconciliation cursor with optional JSON file persistence.

    Stores metadata-only cursors (ETags, timestamps, latest observed PR head
    SHAs, and last verdict states). Never persists diffs, comments, or tokens.
    """

    etags: dict[str, str] = field(default_factory=dict)
    last_poll_at: dict[str, str] = field(default_factory=dict)
    last_seen_updated_at: dict[str, str] = field(default_factory=dict)
    pr_heads: dict[str, str] = field(default_factory=dict)
    pr_ops_last_heads: dict[str, str] = field(default_factory=dict)
    pr_ops_last_bases: dict[str, str] = field(default_factory=dict)
    pr_ops_base_floors: dict[str, str] = field(default_factory=dict)
    pr_ops_floored_deliveries: dict[str, str] = field(default_factory=dict)
    open_prs_by_repo: dict[str, list[int]] = field(default_factory=dict)
    last_verdicts: dict[str, dict[str, str]] = field(default_factory=dict)
    path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "code_mower.githubAppCheckpoint.v1",
            "etags": dict(sorted(self.etags.items())),
            "last_poll_at": dict(sorted(self.last_poll_at.items())),
            "last_seen_updated_at": dict(sorted(self.last_seen_updated_at.items())),
            "pr_heads": dict(sorted(self.pr_heads.items())),
            "pr_ops_last_heads": dict(sorted(self.pr_ops_last_heads.items())),
            "pr_ops_last_bases": dict(sorted(self.pr_ops_last_bases.items())),
            "pr_ops_base_floors": dict(sorted(self.pr_ops_base_floors.items())),
            "pr_ops_floored_deliveries": dict(sorted(self.pr_ops_floored_deliveries.items())),
            "open_prs_by_repo": {
                k: sorted(set(v)) for k, v in sorted(self.open_prs_by_repo.items())
            },
            "last_verdicts": dict(sorted(self.last_verdicts.items())),
        }

    @classmethod
    def load(cls, path: Path) -> ReconciliationCheckpoint:
        resolved = Path(path).expanduser()
        checkpoint = cls(path=resolved)
        if not resolved.is_file():
            return checkpoint
        raw = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return checkpoint
        for field_name in ("etags", "last_poll_at", "last_seen_updated_at", "pr_heads", "pr_ops_last_heads", "pr_ops_last_bases", "pr_ops_base_floors", "pr_ops_floored_deliveries"):
            mapping = raw.get(field_name)
            if isinstance(mapping, dict):
                setattr(
                    checkpoint,
                    field_name,
                    {str(k): str(v) for k, v in mapping.items() if isinstance(k, str)},
                )
        raw_open_prs = raw.get("open_prs_by_repo")
        if isinstance(raw_open_prs, dict):
            cleaned_open: dict[str, list[int]] = {}
            for repo_key, pr_list in raw_open_prs.items():
                if isinstance(repo_key, str) and isinstance(pr_list, list):
                    nums = sorted(
                        {num for num in pr_list if type(num) is int and num > 0}
                    )
                    cleaned_open[repo_key] = nums
            checkpoint.open_prs_by_repo = cleaned_open
        raw_verdicts = raw.get("last_verdicts")
        if isinstance(raw_verdicts, dict):
            cleaned_verdicts: dict[str, dict[str, str]] = {}
            for key, value in raw_verdicts.items():
                if isinstance(key, str) and isinstance(value, dict):
                    cleaned_verdicts[key] = {
                        str(k): str(v)
                        for k, v in value.items()
                        if k in {"head_sha", "state", "description", "updated_at"}
                    }
            checkpoint.last_verdicts = cleaned_verdicts
        return checkpoint

    def save(self) -> None:
        if self.path is None:
            return
        target = self.path.expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".cm-ckpt-", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_path, target)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


_UNSET_LINE_COUNT: Any = object()


@dataclass(frozen=True)
class ChangedFileMetadata:
    """Strictly metadata-only PR changed-file entry (zero patch or file contents)."""

    filename: str
    status: str = "modified"
    additions: int = _UNSET_LINE_COUNT
    deletions: int = _UNSET_LINE_COUNT
    previous_filename: str | None = None
    has_line_counts: bool | None = None

    def __post_init__(self) -> None:
        add_omitted = self.additions is _UNSET_LINE_COUNT
        del_omitted = self.deletions is _UNSET_LINE_COUNT
        if add_omitted:
            object.__setattr__(self, "additions", 0)
        if del_omitted:
            object.__setattr__(self, "deletions", 0)
        if self.has_line_counts is None:
            object.__setattr__(self, "has_line_counts", not (add_omitted or del_omitted))


def _normalize_changed_file_entry(
    entry: ChangedFileMetadata | Mapping[str, Any] | tuple[Any, ...] | str,
) -> ChangedFileMetadata | None:
    if isinstance(entry, ChangedFileMetadata):
        cleaned = entry.filename.strip()
        return entry if cleaned else None
    if isinstance(entry, str):
        cleaned = entry.strip()
        return ChangedFileMetadata(filename=cleaned, has_line_counts=False) if cleaned else None
    if isinstance(entry, Mapping):
        filename = str(entry.get("filename") or "").strip()
        if not filename:
            return None
        additions = entry.get("additions")
        deletions = entry.get("deletions")
        has_counts = type(additions) is int and additions >= 0 and type(deletions) is int and deletions >= 0
        raw_prev = entry.get("previous_filename")
        previous_filename = (
            raw_prev.strip() if isinstance(raw_prev, str) and raw_prev.strip() else None
        )
        return ChangedFileMetadata(
            filename=filename,
            status=str(entry.get("status") or "modified").strip().lower(),
            additions=additions if type(additions) is int and additions >= 0 else 0,
            deletions=deletions if type(deletions) is int and deletions >= 0 else 0,
            previous_filename=previous_filename,
            has_line_counts=has_counts,
        )
    if isinstance(entry, tuple) and len(entry) >= 1:
        filename = str(entry[0] or "").strip()
        if not filename:
            return None
        status = str(entry[1] or "modified").strip().lower() if len(entry) > 1 else "modified"
        raw_add = entry[2] if len(entry) > 2 else None
        raw_del = entry[3] if len(entry) > 3 else None
        has_counts = len(entry) >= 4 and type(raw_add) is int and raw_add >= 0 and type(raw_del) is int and raw_del >= 0
        raw_prev = entry[4] if len(entry) > 4 else None
        previous_filename = (
            raw_prev.strip() if isinstance(raw_prev, str) and raw_prev.strip() else None
        )
        return ChangedFileMetadata(
            filename=filename,
            status=status,
            additions=raw_add if type(raw_add) is int and raw_add >= 0 else 0,
            deletions=raw_del if type(raw_del) is int and raw_del >= 0 else 0,
            previous_filename=previous_filename,
            has_line_counts=has_counts,
        )
    return None


def _matches_protected_path(filename: str, prefixes: Sequence[str]) -> bool:
    normalized = filename.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/").lower()
    if not normalized:
        return False
    for raw_prefix in prefixes:
        prefix = str(raw_prefix or "").replace("\\", "/")
        while prefix.startswith("./"):
            prefix = prefix[2:]
        prefix = prefix.lstrip("/").lower()
        if not prefix:
            continue
        if prefix.endswith("/"):
            if normalized == prefix[:-1] or normalized.startswith(prefix):
                return True
        elif normalized == prefix or normalized.startswith(prefix + "/"):
            return True
    return False


def _is_test_file_path(filename: str) -> bool:
    normalized = filename.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/").lower()
    if not normalized:
        return False
    if (
        normalized.startswith("tests/")
        or "/tests/" in normalized
        or normalized.startswith("test/")
        or "/test/" in normalized
    ):
        return True
    base = normalized.rsplit("/", 1)[-1]
    return (
        base.startswith("test_")
        or "_test." in base
        or ".test." in base
        or ".spec." in base
        or "_spec." in base
    )


def _triggers_test_integrity_guard(entry: ChangedFileMetadata) -> bool:
    current_is_test = _is_test_file_path(entry.filename)
    prev_is_test = bool(
        entry.previous_filename and _is_test_file_path(entry.previous_filename)
    )
    if prev_is_test and not current_is_test:
        # Renaming a test file out of test paths disables test coverage without owner approval.
        return True
    if not current_is_test and not prev_is_test:
        return False
    return entry.status == "removed" or (entry.deletions > 0 and entry.additions == 0)


@dataclass(frozen=True)
class PullRequestSnapshot:
    """Metadata-only live pull request snapshot (zero diff/patch content)."""

    repo: str
    repo_id: int | None
    pr_number: int
    head_sha: str
    state: str
    draft: bool
    author: str
    labels: tuple[str, ...]
    head_ref: str
    base_ref: str
    updated_at: str
    default_branch: str = ""
    changed_files: tuple[ChangedFileMetadata | Mapping[str, Any] | tuple[Any, ...] | str, ...] | None = None
    changed_files_incomplete: bool = False
    check_runs: tuple[Mapping[str, Any], ...] = ()
    commit_statuses: tuple[Mapping[str, Any], ...] = ()
    comments: tuple[Mapping[str, Any], ...] = ()
    publication_runs: Mapping[int, Mapping[str, Any]] = field(default_factory=dict)
    actions_read_enabled: bool = False
    owner_approved: bool = False
    invalid_gate_override_reason: str | None = None
    verified_check_workflows: Mapping[tuple[int, int], str] = field(default_factory=dict)
    verified_housekeeping_passing_workflows: Mapping[int, int | None] = field(default_factory=dict)
    verified_non_housekeeping_workflows: Mapping[int, int | None] = field(default_factory=dict)
    repo_private: bool | None = None
    additions: int | None = None
    deletions: int | None = None
    changed_files_count: int | None = None
    diff_bytes: int | None = None
    repo_policy: policy_parity.RepoPolicy | None = None
    decision_authorities: tuple[str, ...] = ()
    decision_authorities_override: bool = False
    owner_logins: tuple[str, ...] = ()
    owner_changes_requested: bool = False
    base_sha: str = ""
    latest_base_change_at: str = ""
    app_bot_login: str = ""
    p2_round_diffs: Mapping[tuple[str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = field(default_factory=dict)
    p2_round_ci_passed: Mapping[str, bool] = field(default_factory=dict)


@dataclass(frozen=True)
class GateVerdict:
    """Computed deterministic merge-bar verdict bound to an exact ``head_sha``."""

    repo: str
    pr_number: int
    head_sha: str
    state: str  # "success" | "pending" | "failure" | "error"
    description: str
    context: str = GATE_STATUS_CONTEXT
    target_url: str | None = None
    reasons: tuple[str, ...] = ()
    pr_budget: Mapping[str, Any] | None = None
    pr_budget_summary: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "repo": self.repo,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "context": self.context,
            "state": self.state,
            "description": self.description,
            "target_url": self.target_url,
            "reasons": list(self.reasons),
        }
        if self.pr_budget is not None:
            payload["pr_budget"] = dict(self.pr_budget)
        if self.pr_budget_summary is not None:
            payload["pr_budget_summary"] = self.pr_budget_summary
        return payload


PR_BUDGET_AGGREGATE_SCHEMA = "code_mower.prBudgetAggregate.v1"


def _as_non_negative_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _has_explicit_file_line_counts(entry: Any) -> bool:
    if isinstance(entry, ChangedFileMetadata):
        return (
            entry.has_line_counts is True
            and _as_non_negative_int(entry.additions) is not None
            and _as_non_negative_int(entry.deletions) is not None
        )
    if isinstance(entry, Mapping):
        return _as_non_negative_int(entry.get("additions")) is not None and _as_non_negative_int(entry.get("deletions")) is not None
    if isinstance(entry, tuple) and len(entry) >= 4:
        return _as_non_negative_int(entry[2]) is not None and _as_non_negative_int(entry[3]) is not None
    return False


def evaluate_snapshot_pr_budget(
    snapshot: PullRequestSnapshot,
    *,
    thresholds: pr_budget.PrBudgetThresholds | None = None,
) -> pr_budget.PrBudgetReport | None:
    """Compute an advisory PR budget report from snapshot metadata (never blocks merge)."""
    diff_bytes = _as_non_negative_int(snapshot.diff_bytes)
    additions = _as_non_negative_int(snapshot.additions)
    deletions = _as_non_negative_int(snapshot.deletions)
    files_count = _as_non_negative_int(snapshot.changed_files_count)
    if additions is not None and deletions is not None and files_count is not None:
        return pr_budget.evaluate_pr_budget(
            added_lines=additions,
            deleted_lines=deletions,
            changed_files=files_count,
            diff_bytes=diff_bytes,
            thresholds=thresholds,
        )
    if snapshot.changed_files is not None and not snapshot.changed_files_incomplete:
        if not all(_has_explicit_file_line_counts(item) for item in snapshot.changed_files):
            return None
        normalized = [
            parsed for item in snapshot.changed_files if (parsed := _normalize_changed_file_entry(item)) is not None
        ]
        if len(normalized) != len(snapshot.changed_files):
            return None
        return pr_budget.evaluate_pr_budget(
            added_lines=sum(entry.additions for entry in normalized),
            deleted_lines=sum(entry.deletions for entry in normalized),
            changed_files=len(normalized),
            diff_bytes=diff_bytes,
            thresholds=thresholds,
        )
    return None


GateEvaluator = Callable[[PullRequestSnapshot], GateVerdict]

_VERDICT_SEVERITY: Mapping[str, int] = {
    "error": 3,
    "failure": 2,
    "pending": 1,
    "success": 0,
}


def aggregate_shared_head_verdict(verdicts: Sequence[GateVerdict]) -> GateVerdict:
    """Deterministically combine verdicts for open PRs sharing one ``head_sha``.

    GitHub commit statuses are keyed by ``(repo, head_sha, context)`` rather
    than PR number. Sorting by ``pr_number`` and selecting the strictest state
    (``error`` > ``failure`` > ``pending`` > ``success``) ensures the published
    status is completely order-independent and never oscillates when multiple
    open PRs point at the same commit.
    """

    if not verdicts:
        raise ValueError("aggregate_shared_head_verdict requires at least one verdict")
    by_pr: dict[int, GateVerdict] = {}
    for verdict in verdicts:
        by_pr[verdict.pr_number] = verdict
    ordered = [by_pr[pr_num] for pr_num in sorted(by_pr)]
    if len(ordered) == 1:
        return ordered[0]

    strictest_rank = max(_VERDICT_SEVERITY.get(v.state, 3) for v in ordered)
    strictest = [v for v in ordered if _VERDICT_SEVERITY.get(v.state, 3) == strictest_rank]
    primary = strictest[0]
    pr_list = ", ".join(f"#{v.pr_number}" for v in ordered)
    description = f"Shared HEAD ({pr_list}): #{primary.pr_number} {primary.description}"[:140]
    reasons = tuple(sorted({r for v in ordered for r in v.reasons} | {"shared_head_aggregated"}))
    budget_entries = [(v.pr_number, v.pr_budget, v.pr_budget_summary) for v in ordered if v.pr_budget is not None]
    unevaluated_prs = [v.pr_number for v in ordered if v.pr_budget is None]
    agg_budget: dict[str, Any] | None = None
    agg_summary: str | None = None
    if budget_entries:
        exceeded = [entry for entry in budget_entries if entry[1].get("within_budget") is False]
        has_unknown = any(entry[1].get("within_budget") is None for entry in budget_entries)
        complete = not unevaluated_prs and not has_unknown
        agg_within: bool | None = False if exceeded else (True if complete else None)
        agg_budget = {
            "schema": PR_BUDGET_AGGREGATE_SCHEMA,
            "advisory": True,
            "within_budget": agg_within,
            "complete": complete,
            "unevaluated_prs": unevaluated_prs,
            "breaches": [f"PR #{pr_num}: {msg}" for pr_num, b, _ in exceeded for msg in (b.get("breaches") or ())],
            "recommendations": list(dict.fromkeys(rec for _, b, _ in exceeded for rec in (b.get("recommendations") or ()))),
            "by_pr": {str(pr_num): dict(b) for pr_num, b, _ in budget_entries},
        }
        summary_lines = [f"PR #{pr_num}: {summary}" for pr_num, _, summary in (exceeded or budget_entries) if summary]
        if unevaluated_prs:
            missing_list = ", ".join(f"PR #{num}" for num in unevaluated_prs)
            summary_lines.append(f"PR budget (advisory): incomplete ({missing_list} unevaluated)")
        agg_summary = "\n".join(summary_lines) if summary_lines else None
    return GateVerdict(
        repo=primary.repo,
        pr_number=ordered[0].pr_number,
        head_sha=primary.head_sha,
        state=primary.state,
        description=description,
        context=primary.context,
        target_url=primary.target_url,
        reasons=reasons,
        pr_budget=agg_budget,
        pr_budget_summary=agg_summary,
    )


def _normalize_audit_product_lane(raw: str) -> str:
    token = vendor_families.normalize_vendor_token(raw)
    base = token.removesuffix("-audit").removesuffix("-review")
    if base in {"cursor-bugbot", "cursor-cloud-agent"}:
        return base
    for cand in (token, base):
        if cand in vendor_families.PREFLIGHT_PROVIDERS:
            return vendor_families.PREFLIGHT_PROVIDERS[cand][0]
    return _normalize_audit_lane(raw)


def _normalize_audit_lane(raw: str) -> str:
    cleaned = str(raw or "").strip().lower().replace("_", "-")
    if not cleaned:
        return ""
    if cleaned in _AUDIT_LANE_ALIASES:
        return _AUDIT_LANE_ALIASES[cleaned]
    for suffix in _CANONICAL_LANE_SUFFIXES:
        if cleaned.endswith(suffix):
            stem = cleaned[: -len(suffix)]
            resolved = _AUDIT_LANE_ALIASES.get(stem, stem)
            if resolved in RECOGNIZED_BUILDER_LANES or stem in _AUDIT_LANE_ALIASES:
                return resolved
    return cleaned


def _merge_lane_state(existing: str | None, incoming: str) -> str:
    if existing is None:
        return incoming
    # Fail closed on conflicting evidence for the same lane and head SHA.
    if "blocked" in {existing, incoming}:
        return "blocked"
    if "pending" in {existing, incoming}:
        return "pending"
    return "pass"


def _parse_publication_comment_binding(
    comment: Mapping[str, Any],
    *,
    repo_id: int | None,
    pr_number: int,
    head_sha: str | None,
) -> tuple[dict[str, Any], int, int, str] | None:
    """Parse and strictly validate canonical ``CODE_MOWER_AUDIT_PUBLICATION`` comment bindings."""

    body = str(comment.get("body") or "")
    if audit_publication.MARKER not in body:
        return None
    comment_id = comment.get("id")
    if type(comment_id) is not int or comment_id <= 0:
        return None
    if type(repo_id) is not int or repo_id <= 0:
        return None
    try:
        value = audit_publication.metadata(body)
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return None
    if (
        value["repository_id"] != repo_id
        or value["pr_number"] != pr_number
        or str(value["head_sha_start"]).lower() != str(value["head_sha_end"]).lower()
        or (head_sha is not None and str(value["head_sha_start"]).lower() != head_sha.lower())
    ):
        return None

    run_matches = list(_AUDIT_RUN_MARKER_RE.finditer(body))
    if len(run_matches) != 1:
        return None
    run_id = int(run_matches[0].group(1))
    marker_comment_id = int(run_matches[0].group(2))
    if marker_comment_id != comment_id:
        return None

    wf_matches = list(_PUBLICATION_WORKFLOW_LINE_RE.finditer(body))
    if len(wf_matches) != 1:
        return None
    workflow_head_sha = wf_matches[0].group(1).lower()

    try:
        body_matches = audit_publication.matches_rendered_body(
            body,
            value,
            {"id": run_id, "head_sha": workflow_head_sha},
            comment_id,
        )
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return None
    if not body_matches:
        return None
    return value, run_id, comment_id, workflow_head_sha


def _is_publication_comment_attested(
    snapshot: PullRequestSnapshot,
    *,
    body: str,
    run_id: int,
    comment_id: int,
    target_head_sha: str | None = None,
) -> bool:
    """Verify completed-success publication workflow attestation via real Actions run data.

    Mirrors ``audit_publication.attested()`` (fail-closed): requires real workflow
    run + jobs provenance fetched from ``GET /actions/runs/{run_id}`` and
    ``/actions/runs/{run_id}/jobs`` (enabled via optional ``actions: read``).
    A raw comment whose publication workflow failed, is still running, lacks a
    matching completed-success receipt job, or was collected with
    ``actions_read_enabled=False`` is NEVER accepted as authoritative.
    """

    run = snapshot.publication_runs.get(run_id)
    if not isinstance(run, Mapping) or run.get("id") != run_id:
        return False
    run_repo = run.get("repository") if isinstance(run.get("repository"), Mapping) else {}
    run_repo_name = str(run_repo.get("full_name") or snapshot.repo)
    if run_repo_name.lower() != snapshot.repo.lower():
        return False
    repository: dict[str, Any] = {
        "id": snapshot.repo_id,
        "full_name": run_repo_name,
        "default_branch": snapshot.default_branch,
    }
    raw_run_private = run_repo.get("private")
    run_private = raw_run_private if type(raw_run_private) is bool else None
    if snapshot.repo_private is True or run_private is True:
        repository["private"] = True
    elif (snapshot.repo_private is False and run_private in {None, False}) or (
        snapshot.repo_private is None and run_private is False
    ):
        repository["private"] = False
    return bool(
        audit_publication.attested(
            body=body,
            comment_id=comment_id,
            repo=run_repo_name,
            issue_number=snapshot.pr_number,
            head_sha=(target_head_sha or snapshot.head_sha).lower(),
            run=dict(run),
            repository=repository,
            base_ref=snapshot.base_ref or None,
        )
    )


def _has_unattested_publication_comment_without_actions_read(
    snapshot: PullRequestSnapshot,
    *,
    trusted_audit_authors: frozenset[str] = DEFAULT_TRUSTED_AUDIT_AUTHORS,
) -> bool:
    """Return True if a canonical publication comment exists for HEAD while actions:read is off."""

    if snapshot.actions_read_enabled or snapshot.publication_runs:
        return False
    trusted_lower = {author.lower() for author in trusted_audit_authors}
    if "github-actions[bot]" not in trusted_lower:
        return False
    target_sha = snapshot.head_sha.lower()
    for comment in snapshot.comments:
        author = str(((comment.get("user") or {}).get("login")) or "").strip().lower()
        if author != "github-actions[bot]":
            continue
        if (
            _parse_publication_comment_binding(
                comment,
                repo_id=snapshot.repo_id,
                pr_number=snapshot.pr_number,
                head_sha=target_sha,
            )
            is not None
        ):
            return True
    return False


def _is_trusted_audit_status(
    status_obj: Mapping[str, Any],
    *,
    pr_author: str,
    trusted_creators_lower: frozenset[str],
    trusted_app_slugs_lower: frozenset[str],
) -> bool:
    """Authenticate a ``code-mower/audit/<lane>`` commit status against trusted creators/apps.

    Fail closed: rejects statuses with missing creator/app metadata, untrusted
    creators or apps, and any status created by the PR author themselves.
    """

    creator_obj = status_obj.get("creator")
    creator_login = (
        str(creator_obj.get("login") or "").strip().lower()
        if isinstance(creator_obj, Mapping)
        else ""
    )
    app_obj = status_obj.get("app")
    app_slug = (
        str(app_obj.get("slug") or "").strip().lower()
        if isinstance(app_obj, Mapping)
        else ""
    )
    if not creator_login and not app_slug:
        return False
    if pr_author and creator_login and creator_login == pr_author:
        return False
    if creator_login and creator_login not in trusted_creators_lower:
        return False
    if app_slug and app_slug not in trusted_app_slugs_lower:
        return False
    return True


def _is_trusted_audit_check_run(
    check_run: Mapping[str, Any],
    *,
    pr_author: str,
    trusted_creators_lower: frozenset[str],
    trusted_app_slugs_lower: frozenset[str],
) -> bool:
    """Authenticate a ``code-mower/audit/<lane>`` check run against trusted app slugs/creators.

    Fail closed: requires a non-empty trusted ``app.slug`` and rejects any
    self-authored or untrusted creator metadata.
    """

    app_obj = check_run.get("app")
    app_slug = (
        str(app_obj.get("slug") or "").strip().lower()
        if isinstance(app_obj, Mapping)
        else ""
    )
    if not app_slug or app_slug not in trusted_app_slugs_lower:
        return False
    creator_obj = check_run.get("creator")
    creator_login = (
        str(creator_obj.get("login") or "").strip().lower()
        if isinstance(creator_obj, Mapping)
        else ""
    )
    if pr_author and creator_login and creator_login == pr_author:
        return False
    if creator_login and creator_login not in trusted_creators_lower:
        return False
    return True


def validate_trusted_audit_identities(
    *,
    trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
) -> tuple[frozenset[str], frozenset[str]]:
    """Normalize and validate trusted reviewer app slugs and creators.

    Explicitly rejects ``github-actions`` and ``github-actions[bot]`` so
    PR-branch workflows can never be configured to forge audit verdicts.
    """

    trusted_app_slugs_lower = frozenset(
        str(slug).strip().lower() for slug in trusted_audit_app_slugs if str(slug).strip()
    )
    trusted_creators_lower = frozenset(
        str(creator).strip().lower()
        for creator in trusted_audit_creators
        if str(creator).strip()
    )
    forbidden_slugs = sorted(trusted_app_slugs_lower & FORBIDDEN_TRUSTED_AUDIT_APP_SLUGS)
    if forbidden_slugs:
        raise ValueError(
            "trusted_audit_app_slugs cannot include forbidden workflow app slug(s): "
            f"{', '.join(forbidden_slugs)}"
        )
    forbidden_creators = sorted(trusted_creators_lower & FORBIDDEN_TRUSTED_AUDIT_CREATORS)
    if forbidden_creators:
        raise ValueError(
            "trusted_audit_creators cannot include forbidden workflow creator(s): "
            f"{', '.join(forbidden_creators)}"
        )
    return trusted_app_slugs_lower, trusted_creators_lower


_DECISIVE_REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


def has_exact_head_owner_approval(
    reviews: Sequence[Mapping[str, Any]],
    *,
    head_sha: str,
    owner_logins: Sequence[str] | frozenset[str],
) -> bool:
    """Return True iff a configured owner's latest decisive review approves exact ``head_sha``.

    Fail-closed rules:
    - Empty ``owner_logins`` or empty ``head_sha`` always returns ``False``.
    - Reviews from non-owners are ignored.
    - Non-decisive reviews (``COMMENTED``, ``PENDING``) neither grant nor revoke
      an owner's decisive review state.
    - For each configured owner, only their chronologically latest decisive
      review (``APPROVED``, ``CHANGES_REQUESTED``, or ``DISMISSED``) applies: a
      subsequent ``CHANGES_REQUESTED`` or ``DISMISSED`` revokes earlier approval,
      and any configured owner whose latest decisive review is
      ``CHANGES_REQUESTED`` blocks approval.
    - Approval counts ONLY when ``commit_id`` matches ``head_sha`` exactly.
    """

    target_sha = str(head_sha or "").strip().lower()
    owners_lower = frozenset(
        str(login).strip().lower() for login in owner_logins if str(login).strip()
    )
    if not target_sha or not owners_lower:
        return False

    latest_by_owner: dict[str, tuple[tuple[str, int, int], str, str]] = {}
    for index, review in enumerate(reviews):
        if not isinstance(review, Mapping):
            continue
        user_obj = review.get("user")
        login = (
            str(user_obj.get("login") or "").strip().lower()
            if isinstance(user_obj, Mapping)
            else ""
        )
        if not login or login not in owners_lower:
            continue
        state = str(review.get("state") or "").strip().upper()
        if state not in _DECISIVE_REVIEW_STATES:
            continue
        commit_id = str(review.get("commit_id") or "").strip().lower()
        submitted_at = str(review.get("submitted_at") or "").strip()
        raw_id = review.get("id")
        review_id = raw_id if type(raw_id) is int and raw_id > 0 else 0
        cand_key = (submitted_at, review_id, index)
        prev = latest_by_owner.get(login)
        if prev is None:
            is_newer = True
        else:
            prev_submitted, prev_id, prev_idx = prev[0]
            if submitted_at and prev_submitted:
                is_newer = cand_key >= prev[0]
            elif review_id > 0 and prev_id > 0:
                is_newer = (review_id, index) >= (prev_id, prev_idx)
            else:
                is_newer = index >= prev_idx
        if is_newer:
            latest_by_owner[login] = (cand_key, state, commit_id)

    if any(state == "CHANGES_REQUESTED" for _key, state, _sha in latest_by_owner.values()):
        return False
    return any(
        state == "APPROVED" and commit_id == target_sha
        for _key, state, commit_id in latest_by_owner.values()
    )


def _has_owner_changes_requested(
    reviews: Sequence[Mapping[str, Any]], *, owner_logins: Sequence[str] | frozenset[str]
) -> bool:
    owners_lower = frozenset(str(u).strip().lower() for u in owner_logins if str(u).strip())
    if not owners_lower:
        return False
    latest: dict[str, tuple[tuple[str, int, int], str]] = {}
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, Mapping):
            continue
        user_obj = rev.get("user")
        login = str(user_obj.get("login") or "").strip().lower() if isinstance(user_obj, Mapping) else ""
        state = str(rev.get("state") or "").strip().upper()
        if not login or login not in owners_lower or state not in _DECISIVE_REVIEW_STATES:
            continue
        rid = rev.get("id") if type(rev.get("id")) is int and rev.get("id") > 0 else 0
        key = (str(rev.get("submitted_at") or "").strip(), rid, idx)
        prev = latest.get(login)
        if prev is None or (key >= prev[0] if key[0] and prev[0][0] else (rid, idx) >= (prev[0][1], prev[0][2])):
            latest[login] = (key, state)
    return any(st == "CHANGES_REQUESTED" for _k, st in latest.values())


def _has_recognized_agent_builder_provenance(labels: Sequence[str]) -> bool:
    """Return True iff labels carry only recognized non-human agent builder provenance."""
    raw = [str(lbl).strip() for lbl in labels if str(lbl).strip().lower().startswith("builder:")]
    parsed = {_normalize_audit_lane(lbl.split(":", 1)[1].strip()) for lbl in raw}
    return bool(raw) and all(n in RECOGNIZED_BUILDER_LANES and n != "human" for n in parsed)


def has_exact_head_owner_gate_override(
    timeline_events: Sequence[Mapping[str, Any]],
    *,
    labels: Sequence[str],
    head_sha: str,
    owner_logins: Sequence[str] | frozenset[str],
    override_label: str = DEFAULT_GATE_OVERRIDE_LABEL,
    pr_author: str | None = None,
    repo: str | None = None,
) -> bool:
    """Return True iff a configured owner applied ``override_label`` strictly for exact ``head_sha``."""
    target_sha = str(head_sha or "").strip().lower()
    target_label = str(override_label or "").strip().lower()
    author_lower = str(pr_author or "").strip().lower()
    raw_owners = frozenset(str(u).strip().lower() for u in owner_logins if str(u).strip())
    repo_owner = str(repo or "").strip().split("/", 1)[0].lower() if "/" in str(repo or "") else ""
    allow_solo_self = len(raw_owners) == 1 and bool(repo_owner) and next(iter(raw_owners)) == repo_owner and _has_recognized_agent_builder_provenance(labels)
    owners_lower = raw_owners if allow_solo_self else frozenset(u for u in raw_owners if not author_lower or u != author_lower)
    if not target_sha or not target_label or not owners_lower:
        return False
    if not any(str(lbl).strip().lower() == target_label for lbl in labels):
        return False
    override_actor, override_index, head_move_index, latest_head_matches = "", None, None, False
    for index, event in enumerate(timeline_events):
        if not isinstance(event, Mapping):
            continue
        ev = str(event.get("event") or "").strip().lower()
        if ev == "committed":
            sha = str(event.get("sha") or "").strip().lower()
            if sha:
                head_move_index, latest_head_matches = index, sha == target_sha
        elif ev == "head_ref_force_pushed":
            after = event.get("after_commit")
            after_sha = str(after.get("sha") or after.get("id") or "").strip().lower() if isinstance(after, Mapping) else str(after or "").strip().lower()
            cid = str(event.get("commit_id") or "").strip().lower()
            head_move_index, latest_head_matches = index, (after_sha == target_sha or cid == target_sha)
        elif ev == "head_ref_restored":
            cid = str(event.get("commit_id") or "").strip().lower()
            head_move_index, latest_head_matches = index, (cid == target_sha if cid else latest_head_matches)
        elif ev in {"base_ref_changed", "automatic_base_change_succeeded", "base_ref_force_pushed"}:
            head_move_index = index
        elif ev in {"labeled", "unlabeled"}:
            lbl_obj = event.get("label")
            lbl_name = str(lbl_obj.get("name") or "").strip().lower() if isinstance(lbl_obj, Mapping) else ""
            if lbl_name != target_label:
                continue
            if ev == "unlabeled":
                override_actor, override_index = "", None
            else:
                actor_obj = event.get("actor")
                override_actor = str(actor_obj.get("login") or "").strip().lower() if isinstance(actor_obj, Mapping) else ""
                override_index = index
    return (
        override_index is not None and latest_head_matches and head_move_index is not None
        and override_index > head_move_index and override_actor in owners_lower
    )


def extract_exact_head_audit_verdicts(
    snapshot: PullRequestSnapshot,
    *,
    trusted_audit_authors: frozenset[str] = DEFAULT_TRUSTED_AUDIT_AUTHORS,
    trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
) -> dict[str, str]:
    """Extract lane audit verdicts strictly bound to ``snapshot.head_sha``.

    Accepted exact-HEAD evidence sources:
    1. Canonical ``CODE_MOWER_AUDIT_PUBLICATION`` comments from ``github-actions[bot]``
       (when present in ``trusted_audit_authors``) whose ``repository_id``, ``pr_number``,
       ``head_sha_start``, ``head_sha_end``, ``CODE_MOWER_AUDIT_RUN`` body digest, AND
       completed-success default-branch publication workflow receipt attestation all verify.
    2. Optional opt-in commit statuses on ``snapshot.head_sha`` with context
       ``code-mower/audit/<lane>`` created by an explicitly configured
       ``trusted_audit_creators`` / ``trusted_audit_app_slugs`` identity (empty ``()`` by
       default so PR-branch ``github-actions`` workflows cannot forge statuses; never
       accepts empty metadata or the PR author).
    3. Optional opt-in check runs on ``snapshot.head_sha`` with name
       ``code-mower/audit/<lane>`` owned by an explicitly configured
       ``trusted_audit_app_slugs`` identity (empty ``()`` by default).

    PR labels (``<lane>-audit-done``), unauthenticated statuses/check-runs, and
    unattested comments are never accepted as exact-HEAD proof.
    """

    target_sha = snapshot.head_sha.lower()
    pr_author_lower = str(snapshot.author or "").strip().lower()
    trusted_app_slugs_lower, trusted_creators_lower = validate_trusted_audit_identities(
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
    )
    verdicts: dict[str, str] = {}

    # 1. Authenticated exact-HEAD commit statuses (newest trusted status first).
    seen_audit_status_lanes: set[str] = set()
    for st in snapshot.commit_statuses:
        ctx = str(st.get("context") or "").strip()
        if not ctx.startswith(AUDIT_STATUS_PREFIX):
            continue
        lane = _normalize_audit_product_lane(ctx[len(AUDIT_STATUS_PREFIX) :])
        if not lane or lane in seen_audit_status_lanes:
            continue
        if not _is_trusted_audit_status(
            st,
            pr_author=pr_author_lower,
            trusted_creators_lower=trusted_creators_lower,
            trusted_app_slugs_lower=trusted_app_slugs_lower,
        ):
            continue
        seen_audit_status_lanes.add(lane)
        state = str(st.get("state") or "").lower()
        if state == "success":
            verdicts[lane] = _merge_lane_state(verdicts.get(lane), "pass")
        elif state in {"failure", "error"}:
            verdicts[lane] = _merge_lane_state(verdicts.get(lane), "blocked")
        elif state == "pending":
            verdicts[lane] = _merge_lane_state(verdicts.get(lane), "pending")

    # 2. Authenticated exact-HEAD check runs (latest per lane by execution recency:
    #    started_at/id, NOT completed_at first so an in-progress/queued rerun overrides
    #    a stale completed run).
    latest_check_by_lane: dict[str, tuple[tuple[str, int, int], str]] = {}
    for index, run in enumerate(snapshot.check_runs):
        name = str(run.get("name") or "").strip()
        if not name.startswith(AUDIT_STATUS_PREFIX):
            continue
        run_sha = str(run.get("head_sha") or "").strip().lower()
        if run_sha and run_sha != target_sha:
            continue
        if not _is_trusted_audit_check_run(
            run,
            pr_author=pr_author_lower,
            trusted_creators_lower=trusted_creators_lower,
            trusted_app_slugs_lower=trusted_app_slugs_lower,
        ):
            continue
        lane = _normalize_audit_product_lane(name[len(AUDIT_STATUS_PREFIX) :])
        if not lane:
            continue
        status = str(run.get("status") or "").lower()
        conclusion = str(run.get("conclusion") or "").lower()
        if status in NON_TERMINAL_CHECK_STATUSES:
            mapped = "pending"
        elif conclusion == "success":
            mapped = "pass"
        elif conclusion in FAILING_CHECK_CONCLUSIONS:
            mapped = "blocked"
        else:
            mapped = "pending"
        started_at = str(run.get("started_at") or "").strip()
        run_id = run.get("id") if type(run.get("id")) is int else 0
        cand_key = (started_at, run_id, index)
        prev = latest_check_by_lane.get(lane)
        if prev is None:
            is_newer = True
        else:
            prev_started, prev_id, prev_idx = prev[0]
            if started_at and prev_started:
                is_newer = cand_key >= prev[0]
            elif run_id > 0 and prev_id > 0:
                is_newer = (run_id, index) >= (prev_id, prev_idx)
            else:
                is_newer = cand_key >= prev[0]
        if is_newer:
            latest_check_by_lane[lane] = (cand_key, mapped)
    for lane, (_key, mapped) in latest_check_by_lane.items():
        verdicts[lane] = _merge_lane_state(verdicts.get(lane), mapped)

    # 3. Attested canonical CODE_MOWER_AUDIT_PUBLICATION comments bound to exact HEAD.
    eff_owners = policy_parity.merge_decision_authorities(snapshot.repo_policy.owner_logins if snapshot.repo_policy is not None else (), snapshot.owner_logins)
    eff_auth = policy_parity.effective_decision_authorities(snapshot, owners=eff_owners)
    decision_records, _ = policy_parity.collect_trusted_decisions(snapshot.comments, authorities=eff_auth, owner_authorities=eff_owners, head_sha=target_sha, pr_author=snapshot.author, base_ref=snapshot.base_ref, base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at)
    trusted_lower = {author.lower() for author in trusted_audit_authors}
    latest_comment_by_lane: dict[str, tuple[tuple[int, int, int], str]] = {}
    for index, comment in enumerate(snapshot.comments):
        author = str(((comment.get("user") or {}).get("login")) or "").strip().lower()
        if author != "github-actions[bot]" or author not in trusted_lower:
            continue
        parsed = _parse_publication_comment_binding(
            comment,
            repo_id=snapshot.repo_id,
            pr_number=snapshot.pr_number,
            head_sha=target_sha,
        )
        if parsed is None:
            continue
        marker, run_id, comment_id, _workflow_head_sha = parsed
        body = str(comment.get("body") or "")
        if not _is_publication_comment_attested(
            snapshot,
            body=body,
            run_id=run_id,
            comment_id=comment_id,
        ):
            continue
        raw_lane = str(marker.get("lane") or "")
        lane = _normalize_audit_product_lane(raw_lane)
        verdict_val = str(marker.get("verdict") or "").strip().upper()
        if not lane or verdict_val not in {"PASS", "BLOCKED"}:
            continue
        created_at = marker.get("created_at") if type(marker.get("created_at")) is int else 0
        sort_key = (created_at, comment_id, index)
        waived = verdict_val == "BLOCKED" and policy_parity.is_blocked_publication_waived(comment, marker, lane=raw_lane, decision_records=decision_records, latest_base_change_at=snapshot.latest_base_change_at)
        mapped = "pass" if (verdict_val == "PASS" or waived) else "blocked"
        prev = latest_comment_by_lane.get(lane)
        if prev is None or sort_key >= prev[0]:
            latest_comment_by_lane[lane] = (sort_key, mapped)
    for lane, (_key, mapped) in latest_comment_by_lane.items():
        verdicts[lane] = _merge_lane_state(verdicts.get(lane), mapped)

    return verdicts


def default_metadata_gate_evaluator(
    snapshot: PullRequestSnapshot,
    *,
    trusted_audit_authors: frozenset[str] = DEFAULT_TRUSTED_AUDIT_AUTHORS,
    trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
    require_changed_files: bool = True,
    protected_path_prefixes: Sequence[str] = DEFAULT_PROTECTED_PATH_PREFIXES,
    owner_approval_labels: frozenset[str] = frozenset(),
    budget_thresholds: pr_budget.PrBudgetThresholds | None = None,
) -> GateVerdict:
    verdict = _evaluate_metadata_gate_core(
        snapshot,
        trusted_audit_authors=trusted_audit_authors,
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
        require_changed_files=require_changed_files,
        protected_path_prefixes=protected_path_prefixes,
        owner_approval_labels=owner_approval_labels,
    )
    budget_report = evaluate_snapshot_pr_budget(snapshot, thresholds=budget_thresholds)
    if budget_report is None:
        return verdict
    return replace(
        verdict,
        pr_budget=budget_report.to_dict(),
        pr_budget_summary=pr_budget.format_pr_budget_summary(budget_report).strip(),
    )


def _evaluate_metadata_gate_core(
    snapshot: PullRequestSnapshot,
    *,
    trusted_audit_authors: frozenset[str] = DEFAULT_TRUSTED_AUDIT_AUTHORS,
    trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
    require_changed_files: bool = True,
    protected_path_prefixes: Sequence[str] = DEFAULT_PROTECTED_PATH_PREFIXES,
    owner_approval_labels: frozenset[str] = frozenset(),
) -> GateVerdict:
    """Deterministic metadata-only merge-bar evaluator enforcing exact-HEAD and green CI.

    Checks (fail-closed):
    - Draft PR -> ``pending``.
    - Non-gate CI check runs AND latest per-context commit statuses failing ->
      ``failure``; non-terminal/pending -> ``pending``.
    - Any ``*-audit-blocked`` label or exact-HEAD blocked verdict -> ``failure``.
    - Independent cross-vendor exact-HEAD audit PASS evidence bound to
      ``snapshot.head_sha`` (excluding PR builder lane) -> ``success`` only when
      all required independent lanes have exact-HEAD PASS evidence; PR labels
      alone never produce ``success``.
    """

    if snapshot.draft:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description="PR is in draft; waiting until ready for review.",
            reasons=("pr_draft",),
        )
    owner_holds = sorted(lbl for lbl in snapshot.labels if lbl.strip().lower() in _OWNER_HOLD_LABELS)
    if owner_holds:
        return GateVerdict(repo=snapshot.repo, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, state="pending", description=f"{owner_holds[0]}: waiting on owner", reasons=("owner_hold_label",))
    if snapshot.invalid_gate_override_reason:
        return GateVerdict(repo=snapshot.repo, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, state="failure", description=f"Owner gate override label is invalid or stale for {snapshot.head_sha[:7]}.", reasons=(snapshot.invalid_gate_override_reason,))
    if snapshot.repo_policy is not None and snapshot.repo_policy.policy_error:
        return GateVerdict(repo=snapshot.repo, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, state="pending", description=f"Default-branch code-mower.yml policy unavailable ({snapshot.repo_policy.policy_error})."[:140], reasons=(snapshot.repo_policy.policy_error,))

    failing_checks: list[str] = []
    pending_checks: list[str] = []
    passing_checks: list[str] = []
    target_sha = snapshot.head_sha.lower()

    for run in snapshot.check_runs:
        name = str(run.get("name") or "").strip()
        app_obj = run.get("app")
        app_slug = str(app_obj.get("slug") or "") if isinstance(app_obj, Mapping) else None
        run_id = _extract_actions_run_id(run, snapshot.repo)
        suite_obj = run.get("check_suite")
        raw_suite_id = suite_obj.get("id") if isinstance(suite_obj, Mapping) else None
        run_suite_id = raw_suite_id if type(raw_suite_id) is int and raw_suite_id > 0 else None
        wf_path = (
            snapshot.verified_check_workflows.get((run_id, run_suite_id))
            if run_id is not None and run_suite_id is not None
            else None
        )
        if _is_internal_code_mower_check(
            name, app_slug=app_slug, is_check_run=True, verified_workflow_path=wf_path,
        ):
            continue
        run_sha = str(run.get("head_sha") or "").strip().lower()
        if run_sha and run_sha != target_sha:
            continue
        status = str(run.get("status") or "").lower()
        conclusion = str(run.get("conclusion") or "").lower()
        if status in NON_TERMINAL_CHECK_STATUSES or status != "completed":
            pending_checks.append(name or "check")
        elif conclusion in FAILING_CHECK_CONCLUSIONS:
            failing_checks.append(name or "check")
        elif conclusion in PASSING_CHECK_CONCLUSIONS:
            slug_l = str(app_slug or "").strip().lower()
            is_verified_hk_passing = False
            is_verified_non_hk = False
            if slug_l == "github-actions" and _INTERNAL_HOUSEKEEPING_CHECK_RE.fullmatch(name.lower()) is not None:
                if run_id is not None and run_id in snapshot.verified_housekeeping_passing_workflows:
                    is_verified_hk_passing = True
                elif run_id is not None and run_id in snapshot.verified_non_housekeeping_workflows:
                    expected_non_hk_suite = snapshot.verified_non_housekeeping_workflows[run_id]
                    is_verified_non_hk = (
                        expected_non_hk_suite is None
                        or run_suite_id is None
                        or run_suite_id == expected_non_hk_suite
                    )
                else:
                    # Fail closed for housekeeping-named github-actions checks when Actions
                    # metadata is unavailable so housekeeping success never satisfies CI.
                    is_verified_hk_passing = True
            if is_verified_non_hk or not is_verified_hk_passing:
                passing_checks.append(name or "check")
        else:
            # Fail closed on unrecognized/missing conclusions rather than treating as green.
            pending_checks.append(name or "check")

    # Evaluate latest status per non-gate CI context in snapshot.commit_statuses.
    seen_ci_contexts: set[str] = set()
    for st in snapshot.commit_statuses:
        ctx = str(st.get("context") or "").strip()
        if _is_internal_code_mower_check(ctx, is_check_run=False) or ctx in seen_ci_contexts:
            continue
        seen_ci_contexts.add(ctx)
        state = str(st.get("state") or "").lower()
        if state in {"failure", "error"}:
            failing_checks.append(ctx or "status")
        elif state == "success":
            passing_checks.append(ctx or "status")
        else:
            pending_checks.append(ctx or "status")

    if failing_checks:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="failure",
            description=f"CI checks failed: {', '.join(sorted(set(failing_checks))[:3])}",
            reasons=("ci_failed",),
        )
    if pending_checks:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=f"Waiting for CI checks: {', '.join(sorted(set(pending_checks))[:3])}",
            reasons=("ci_pending",),
        )

    label_set = set(snapshot.labels)
    effective_protected_paths = tuple(dict.fromkeys((*protected_path_prefixes, *snapshot.repo_policy.protected_paths))) if snapshot.repo_policy is not None else protected_path_prefixes
    exact_head_verdicts = extract_exact_head_audit_verdicts(
        snapshot,
        trusted_audit_authors=trusted_audit_authors,
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
    )
    p2_enabled = bool(snapshot.repo_policy and snapshot.repo_policy.p2_round_limit is not None)
    repo_owner = snapshot.repo.split("/", 1)[0].lower() if "/" in snapshot.repo else ""
    decision_waived_lanes, protected_path_waived, p2_entries, pub_blocked_lanes = policy_parity.collect_publication_signals(snapshot, trusted_audit_authors=trusted_audit_authors, exact_head_verdicts=exact_head_verdicts, collect_p2_history=p2_enabled, parse_binding=_parse_publication_comment_binding, is_attested=_is_publication_comment_attested, norm_lane=_normalize_audit_product_lane, allow_solo_owner_self=_has_recognized_agent_builder_provenance(snapshot.labels), repo_owner=repo_owner)
    blocked_labels = sorted(
        label for label in label_set if label.endswith(("-audit-blocked", "-review-blocked"))
        and _normalize_audit_product_lane(label.removesuffix("-audit-blocked").removesuffix("-review-blocked")) not in decision_waived_lanes
    )
    blocked_head_lanes = sorted(
        lane for lane, state in exact_head_verdicts.items() if state == "blocked"
    )
    if blocked_labels or blocked_head_lanes:
        non_pub_states = extract_exact_head_audit_verdicts(replace(snapshot, comments=()), trusted_audit_authors=trusted_audit_authors, trusted_audit_app_slugs=trusted_audit_app_slugs, trusted_audit_creators=trusted_audit_creators)
        if p2_enabled and snapshot.repo_policy is not None and passing_checks and not any(st in {"blocked", "pending"} for st in non_pub_states.values()) and set(blocked_head_lanes).issubset(pub_blocked_lanes) and (p2_v := _evaluate_p2_cap_override(snapshot, label_set=label_set, blocked_head_lanes=blocked_head_lanes, pub_blocked_lanes=pub_blocked_lanes, exact_head_verdicts=exact_head_verdicts, p2_entries=p2_entries, require_changed_files=require_changed_files, protected_paths=effective_protected_paths, has_test_integrity_approval=snapshot.owner_approved or bool(owner_approval_labels and (label_set & owner_approval_labels)), trusted_audit_creators=trusted_audit_creators)) is not None:
            return p2_v
        details = sorted(set(blocked_labels + [f"{lane}:blocked" for lane in blocked_head_lanes]))
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="failure",
            description=f"Audit blocked: {', '.join(details[:3])}",
            reasons=("audit_blocked",),
        )

    if not passing_checks:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=f"Waiting for affirmative CI evidence on {snapshot.head_sha[:7]}.",
            reasons=("ci_missing",),
        )

    # Identify recognized builder lanes for strict author exclusion and provenance enforcement.
    raw_builder_labels = [
        label for label in label_set if label.lower().startswith("builder:")
    ]
    parsed_builder_lanes: set[str] = set()
    unknown_builder_labels: list[str] = []
    for label in raw_builder_labels:
        suffix = label.split(":", 1)[1].strip()
        normalized = _normalize_audit_lane(suffix)
        if normalized in RECOGNIZED_BUILDER_LANES:
            parsed_builder_lanes.add(normalized)
        else:
            unknown_builder_labels.append(label)

    if not parsed_builder_lanes or unknown_builder_labels:
        detail = (
            f"unrecognized builder label(s): {', '.join(sorted(unknown_builder_labels)[:3])}"
            if unknown_builder_labels
            else "missing recognized builder:<lane> label"
        )
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=(
                f"Waiting for builder provenance on {snapshot.head_sha[:7]}: {detail}"
            )[:140],
            reasons=("builder_provenance_missing",),
        )
    # builder:human establishes non-agent human provenance without excluding AI audit lanes.
    builder_lanes = parsed_builder_lanes - {"human"}
    needed_lanes_set: set[str] = set()
    for label in label_set:
        lbl_low = label.lower()
        if not lbl_low.startswith("needs-"):
            continue
        for suffix in ("-audit", "-review"):
            if lbl_low.endswith(suffix):
                lane_norm = _normalize_audit_product_lane(lbl_low[len("needs-") : -len(suffix)])
                if lane_norm:
                    needed_lanes_set.add(lane_norm)
                break
    needed_lanes = sorted(needed_lanes_set)
    # Require exact-HEAD PASS evidence; PR labels alone never grant merge authority.
    def _excluded_by_builder(lane: str) -> bool:
        return lane in builder_lanes or any(
            vendor_families.same_vendor_family(lane, builder) for builder in builder_lanes
        )

    exact_head_passed = {
        lane for lane, state in exact_head_verdicts.items() if state == "pass"
    }
    independent_passed = sorted(
        lane for lane in exact_head_passed if not _excluded_by_builder(lane)
    )

    unattested_without_actions_read = _has_unattested_publication_comment_without_actions_read(
        snapshot,
        trusted_audit_authors=trusted_audit_authors,
    )

    if needed_lanes:
        missing = [
            lane
            for lane in needed_lanes
            if not _excluded_by_builder(lane) and lane not in exact_head_passed
        ]
        if missing:
            if unattested_without_actions_read:
                return GateVerdict(
                    repo=snapshot.repo,
                    pr_number=snapshot.pr_number,
                    head_sha=snapshot.head_sha,
                    state="pending",
                    description=(
                        f"Publication comment on {snapshot.head_sha[:7]} is unattested "
                        f"(actions:read disabled); enable --actions-read or use a reviewer App."
                    )[:140],
                    reasons=(
                        "unattested_publication_comment_actions_read_disabled",
                        "audit_pending",
                    ),
                )
            return GateVerdict(
                repo=snapshot.repo,
                pr_number=snapshot.pr_number,
                head_sha=snapshot.head_sha,
                state="pending",
                description=(
                    f"Waiting for exact-HEAD independent audit ({snapshot.head_sha[:7]}): "
                    f"{', '.join(missing)}"
                ),
                reasons=("audit_pending",),
            )

    if not independent_passed:
        if unattested_without_actions_read:
            return GateVerdict(
                repo=snapshot.repo,
                pr_number=snapshot.pr_number,
                head_sha=snapshot.head_sha,
                state="pending",
                description=(
                    f"Publication comment on {snapshot.head_sha[:7]} is unattested "
                    f"(actions:read disabled); enable --actions-read or use a reviewer App."
                )[:140],
                reasons=(
                    "unattested_publication_comment_actions_read_disabled",
                    "independent_review_required",
                ),
            )
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=(
                f"Waiting for exact-HEAD independent review verdict for {snapshot.head_sha[:7]}."
            ),
            reasons=("independent_review_required",),
        )

    # ADR #1146 / #1096 metadata-only policy guardrails before publishing success:
    # (a) changed-file metadata must be available and complete when required,
    # (b) protected-path edits require explicit owner approval,
    # (c) test deletions/emptying trigger the test-integrity guard without owner approval.
    if require_changed_files and (snapshot.changed_files_incomplete or snapshot.changed_files is None):
        if snapshot.changed_files_incomplete:
            return GateVerdict(
                repo=snapshot.repo,
                pr_number=snapshot.pr_number,
                head_sha=snapshot.head_sha,
                state="pending",
                description=(
                    f"Policy evidence incomplete: changed-file metadata truncated or count "
                    f"mismatched for {snapshot.head_sha[:7]}."
                )[:140],
                reasons=("changed_file_metadata_incomplete",),
            )
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=(
                f"Policy evidence unavailable: changed-file metadata missing for "
                f"{snapshot.head_sha[:7]}."
            ),
            reasons=("policy_evidence_unavailable",),
        )

    if snapshot.changed_files is not None:
        normalized_files = [
            entry
            for raw in snapshot.changed_files
            if (entry := _normalize_changed_file_entry(raw)) is not None
        ]
        has_test_approval = snapshot.owner_approved or bool(
            owner_approval_labels and (label_set & owner_approval_labels)
        )
        has_prot_approval = has_test_approval or (protected_path_waived and not snapshot.owner_changes_requested)
        if not has_prot_approval:
            protected_hits = sorted(
                {
                    path
                    for entry in normalized_files
                    for path in (
                        (entry.filename, entry.previous_filename)
                        if entry.previous_filename
                        else (entry.filename,)
                    )
                    if _matches_protected_path(path, effective_protected_paths)
                }
            )
            if protected_hits:
                return GateVerdict(
                    repo=snapshot.repo,
                    pr_number=snapshot.pr_number,
                    head_sha=snapshot.head_sha,
                    state="pending",
                    description=(
                        f"Owner action required: protected path modified "
                        f"({', '.join(protected_hits[:2])})."
                    )[:140],
                    reasons=("protected_path_owner_approval_required",),
                )
        if not has_test_approval:
            test_integrity_hits = sorted(
                {
                    (
                        entry.previous_filename
                        if entry.previous_filename
                        and _is_test_file_path(entry.previous_filename)
                        and not _is_test_file_path(entry.filename)
                        else entry.filename
                    )
                    for entry in normalized_files
                    if _triggers_test_integrity_guard(entry)
                }
            )
            if test_integrity_hits:
                return GateVerdict(
                    repo=snapshot.repo,
                    pr_number=snapshot.pr_number,
                    head_sha=snapshot.head_sha,
                    state="failure",
                    description=(
                        f"Owner action required: test integrity guard triggered "
                        f"({', '.join(test_integrity_hits[:2])})."
                    )[:140],
                    reasons=("test_integrity_guard_triggered",),
                )

    return GateVerdict(
        repo=snapshot.repo,
        pr_number=snapshot.pr_number,
        head_sha=snapshot.head_sha,
        state="success",
        description=f"Independent exact-HEAD gate passed ({', '.join(independent_passed)}).",
        reasons=("gate_passed",),
    )


def _evaluate_p2_cap_override(snapshot: PullRequestSnapshot, *, label_set: set[str], blocked_head_lanes: Sequence[str], pub_blocked_lanes: frozenset[str], exact_head_verdicts: Mapping[str, str], p2_entries: Sequence[policy_parity.P2RoundEntry], require_changed_files: bool, protected_paths: Sequence[str], has_test_integrity_approval: bool, trusted_audit_creators: frozenset[str]) -> GateVerdict | None:
    if snapshot.repo_policy is None or (req_info := policy_parity.required_p2_lanes(label_set, blocked_head_lanes=blocked_head_lanes, norm_builder=_normalize_audit_lane, norm_product=_normalize_audit_product_lane, recognized_builders=RECOGNIZED_BUILDER_LANES)) is None:
        return None
    req_p2, b_lanes = req_info
    if any(exact_head_verdicts.get(ln) != "pass" and ln not in pub_blocked_lanes for ln in req_p2):
        return None
    excl = lambda ln: ln in b_lanes or any(vendor_families.same_vendor_family(ln, b) for b in b_lanes)  # noqa: E731
    if (p2_eval := policy_parity.evaluate_p2_history(p2_entries, current_head_sha=snapshot.head_sha, repo_policy=snapshot.repo_policy, required_lanes=req_p2, current_ci_passed=True, round_diffs=snapshot.p2_round_diffs, round_ci_passed=snapshot.p2_round_ci_passed)) is None or not (p2_eval.eligible or p2_eval.owner_decision_required):
        return None
    if require_changed_files and (snapshot.changed_files_incomplete or snapshot.changed_files is None):
        return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "pending", f"Policy evidence unavailable for P2 graduation on {snapshot.head_sha[:7]}.", reasons=("changed_file_metadata_incomplete" if snapshot.changed_files_incomplete else "policy_evidence_unavailable",))
    nfiles = [e for r in (snapshot.changed_files or ()) if (e := _normalize_changed_file_entry(r)) is not None]
    prot_hits = sorted({p for e in nfiles for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if _matches_protected_path(p, protected_paths)})
    test_hits = sorted({(e.previous_filename if e.previous_filename and _is_test_file_path(e.previous_filename) and not _is_test_file_path(e.filename) else e.filename) for e in nfiles if _triggers_test_integrity_guard(e)})
    if test_hits and not has_test_integrity_approval:
        return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "failure", f"Owner action required: test integrity guard triggered ({', '.join(test_hits[:2])})."[:140], reasons=("test_integrity_guard_triggered",))
    out = policy_parity.resolve_p2_cap_verdict(p2_eval, comments=snapshot.comments, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, protected_hits=prot_hits, independent_passed=sorted(ln for ln, st in exact_head_verdicts.items() if st == "pass" and not excl(ln)), trusted_authors=(*trusted_audit_creators, snapshot.app_bot_login, *snapshot.owner_logins, *(snapshot.repo_policy.owner_logins if snapshot.repo_policy else ())), base_ref=snapshot.base_ref, base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at)
    return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, out[0], out[1], reasons=out[2]) if out else None


@dataclass(frozen=True)
class _HeadMoved:
    """Internal sentinel when PR head or gate-relevant PR metadata drifts mid-evaluation."""

    head_sha: str
    repo_id: int | None
    reason: str = "head_moving"


def _pr_metadata_fingerprint(pr_payload: Mapping[str, Any]) -> tuple[Any, ...]:
    """Canonical tuple of gate-relevant PR metadata for snapshot drift detection."""

    head_obj = pr_payload.get("head") or {}
    base_obj = pr_payload.get("base") or {}
    repo_obj = base_obj.get("repo") or {}
    labels = tuple(
        sorted(
            str(item.get("name") or "")
            for item in (pr_payload.get("labels") or [])
            if isinstance(item, Mapping) and item.get("name")
        )
    )
    raw_changed_files = pr_payload.get("changed_files")
    changed_files = (
        raw_changed_files
        if type(raw_changed_files) is int and raw_changed_files >= 0
        else None
    )
    return (
        str(pr_payload.get("state") or "").lower(),
        str(head_obj.get("sha") or "").lower(),
        labels,
        bool(pr_payload.get("draft", False)),
        str(base_obj.get("ref") or ""),
        str(base_obj.get("sha") or "").lower(),
        changed_files,
        str(head_obj.get("ref") or ""),
        str((pr_payload.get("user") or {}).get("login") or ""),
        str(repo_obj.get("default_branch") or ""),
        repo_obj.get("private") if type(repo_obj.get("private")) is bool else None,
    )


@dataclass(frozen=True)
class PrReconcileResult:
    """Structured outcome of reconciling a single PR."""

    repo: str
    pr_number: int
    head_sha: str
    source: str
    profile: str
    status: str  # "published" | "skipped_unchanged" | "skipped_fresh" | "deferred_rate_limit" | "shadow_observed" | "pr_closed" | "halted" | "error" | "head_moving" | "dispatched"
    verdict: GateVerdict | None = None
    publish_result: StatusPublishResult | None = None
    stale_expected_head: bool = False
    evaluation_passes: int = 1
    coalesced: bool = False
    owner_action: OwnerActionDiagnostic | None = None
    error: str | None = None
    pr_ops_plan: PrOpsPlan | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "source": self.source,
            "profile": self.profile,
            "status": self.status,
            "verdict": self.verdict.to_dict() if self.verdict else None,
            "publish_result": self.publish_result.to_dict() if self.publish_result else None,
            "stale_expected_head": self.stale_expected_head,
            "evaluation_passes": self.evaluation_passes,
            "coalesced": self.coalesced,
            "owner_action": self.owner_action.to_dict() if self.owner_action else None,
            "error": self.error,
            "pr_ops_plan": self.pr_ops_plan.to_dict() if self.pr_ops_plan else None,
        }


@dataclass(frozen=True)
class WebhookHandleResult:
    """Outcome of handling one inbound GitHub webhook HTTP request."""

    status: str
    delivery_id: str
    event_type: str
    repo: str | None = None
    pr_number: int | None = None
    dispatch_receipt: DispatchReceipt | None = None
    owner_action: OwnerActionDiagnostic | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "delivery_id": self.delivery_id,
            "event_type": self.event_type,
            "repo": self.repo,
            "pr_number": self.pr_number,
            "dispatch_receipt": (
                self.dispatch_receipt.to_dict() if self.dispatch_receipt else None
            ),
            "owner_action": self.owner_action.to_dict() if self.owner_action else None,
        }


@dataclass(frozen=True)
class RepoPollResult:
    """Per-repository outcome from a single polling reconciliation sweep."""

    repo: str
    status: str  # "reconciled" | "not_modified" | "halted" | "error"
    not_modified: bool
    etag: str | None
    open_pr_count: int
    pr_results: tuple[PrReconcileResult, ...] = ()
    owner_action: OwnerActionDiagnostic | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "status": self.status,
            "not_modified": self.not_modified,
            "etag": self.etag,
            "open_pr_count": self.open_pr_count,
            "pr_results": [item.to_dict() for item in self.pr_results],
            "owner_action": self.owner_action.to_dict() if self.owner_action else None,
            "error": self.error,
        }


@dataclass(frozen=True)
class PollSweepReport:
    """Aggregate report from ``Reconciler.poll_once()`` (``--once``)."""

    schema: str
    profile: str
    observed_at: str
    halted: bool
    repositories: tuple[RepoPollResult, ...]
    owner_action: OwnerActionDiagnostic | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "profile": self.profile,
            "observed_at": self.observed_at,
            "halted": self.halted,
            "repositories": [repo.to_dict() for repo in self.repositories],
            "owner_action": self.owner_action.to_dict() if self.owner_action else None,
        }


@dataclass
class _RefCountedLock:
    lock: threading.Lock = field(default_factory=threading.Lock)
    waiters: int = 0


class Reconciler:
    """DB-free polling-first GitHub App reconciler with optional webhook acceleration."""

    def __init__(
        self,
        client: GitHubAppClient,
        *,
        webhook_secret: str | None = None,
        evaluator: GateEvaluator | None = None,
        dispatcher: TaskDispatcher | None = None,
        deduplicator: DeliveryDeduplicator | None = None,
        coordinator: EvaluationCoordinator | None = None,
        checkpoint: ReconciliationCheckpoint | None = None,
        clock: Callable[[], float] | None = None,
        fetch_files_metadata: bool = True,
        fetch_comments_metadata: bool = True,
        max_checkpoint_pr_entries: int = DEFAULT_MAX_CHECKPOINT_PR_ENTRIES,
        settled_pr_refresh_ttl_seconds: float = DEFAULT_SETTLED_PR_REFRESH_TTL_SECONDS,
        trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
        trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
        owner_logins: Sequence[str] | frozenset[str] = (),
        decision_authorities: Sequence[str] | frozenset[str] | None = None,
        repo_policies: Mapping[str, policy_parity.RepoPolicy] | None = None,
        repo_configs: Mapping[str, Mapping[str, Any]] | None = None,
        p2_diff_provider: Callable[[str, str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None] | None = None,
        budget_thresholds: pr_budget.PrBudgetThresholds | None = None,
        repo_modes: Mapping[str, str] | None = None,
        shadow_status_context: str | None = None,
        gate_override_label: str = DEFAULT_GATE_OVERRIDE_LABEL,
    ) -> None:
        if budget_thresholds is not None and not isinstance(budget_thresholds, pr_budget.PrBudgetThresholds):
            raise TypeError("budget_thresholds must be a PrBudgetThresholds instance")
        validated_slugs, validated_creators = validate_trusted_audit_identities(
            trusted_audit_app_slugs=trusted_audit_app_slugs,
            trusted_audit_creators=trusted_audit_creators,
        )
        self._trusted_audit_app_slugs = tuple(sorted(validated_slugs))
        self._trusted_audit_creators = tuple(sorted(validated_creators))
        self._owner_logins = tuple(
            sorted({str(login).strip().lower() for login in owner_logins if str(login).strip()})
        )
        self._decision_authorities_override = decision_authorities is None and bool(os.environ.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE", "").strip())
        self._decision_authorities = policy_parity.merge_decision_authorities(() if self._decision_authorities_override else self._owner_logins, include_env=True) if decision_authorities is None else policy_parity.merge_decision_authorities(self._owner_logins, decision_authorities)
        self._repo_policies, self._p2_diff_provider = {normalize_repo_slug(k): v for k, v in (policy_parity.load_repo_policies_from_env() if repo_policies is None else repo_policies).items()}, (policy_parity.load_p2_diff_provider_from_env() if p2_diff_provider is None else p2_diff_provider)
        raw_repo_cfgs = policy_parity.load_repo_configs_from_env() if (repo_configs is None and repo_policies is None) else (repo_configs or {})
        self._repo_configs: dict[str, Mapping[str, Any]] = {normalize_repo_slug(k): v for k, v in raw_repo_cfgs.items() if isinstance(v, Mapping)}
        self._gate_override_label = (
            DEFAULT_GATE_OVERRIDE_LABEL if gate_override_label is None else str(gate_override_label).strip().lower()
        )
        self._budget_thresholds = budget_thresholds
        self._client = client
        self._shadow_status_context = validate_shadow_status_context(shadow_status_context)
        client_profile = getattr(client, "profile", None)
        client_allowlist = getattr(client, "allowlist", None)
        mutations_enabled = bool(getattr(client_profile, "mutations_enabled", False))
        if self._shadow_status_context is not None and not mutations_enabled:
            raise PermissionProfileError("shadow_status_context requires profile 'active'")
        resolved_repo_modes: dict[str, str] = {}
        for raw_repo, raw_mode in (repo_modes or {}).items():
            slug_key, mode_val = client.allowlist.assert_allowed(raw_repo), str(raw_mode or "").strip().lower()
            if mode_val not in REPO_PUBLISH_MODES or (mode_val == "active" and not mutations_enabled):
                raise PermissionProfileError(f"invalid publish mode {raw_mode!r} for {slug_key!r}")
            resolved_repo_modes[slug_key] = mode_val
        default_mode = "shadow" if repo_modes is not None else ("active" if mutations_enabled else "shadow")
        allowed_repos = getattr(client_allowlist, "repositories", ())
        self._repo_modes = {slug: resolved_repo_modes.get(slug, default_mode) for slug in allowed_repos}
        if self._shadow_status_context is not None and not any(m == "shadow" for m in self._repo_modes.values()):
            raise PermissionProfileError("shadow_status_context requires at least one repo in shadow mode")
        self._webhook_secret = webhook_secret
        if evaluator is not None:
            self._evaluator: GateEvaluator = evaluator
        else:
            self._evaluator = partial(
                default_metadata_gate_evaluator,
                trusted_audit_app_slugs=self._trusted_audit_app_slugs,
                trusted_audit_creators=self._trusted_audit_creators,
                budget_thresholds=self._budget_thresholds,
            )
        self._deduplicator = (
            deduplicator if deduplicator is not None else DeliveryDeduplicator(clock=clock)
        )
        self._coordinator = (
            coordinator if coordinator is not None else EvaluationCoordinator()
        )
        self._checkpoint = (
            checkpoint if checkpoint is not None else ReconciliationCheckpoint()
        )
        self._checkpoint_lock = threading.RLock()
        self._max_checkpoint_pr_entries = max(1, int(max_checkpoint_pr_entries))
        self._settled_pr_refresh_ttl_seconds = max(0.0, float(settled_pr_refresh_ttl_seconds))
        self._pr_poll_freshness: OrderedDict[str, tuple[str, str, str, float]] = OrderedDict()
        self._pr_ops_last_heads: OrderedDict[str, str] = OrderedDict(self._checkpoint.pr_ops_last_heads)
        self._pr_ops_last_bases: OrderedDict[str, str] = OrderedDict(self._checkpoint.pr_ops_last_bases)
        self._pr_ops_base_floors: OrderedDict[str, str] = OrderedDict(self._checkpoint.pr_ops_base_floors)
        self._pending_pr_ops_transitions: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._pr_ops_transition_seq: OrderedDict[str, int] = OrderedDict()
        self._recorded_transition_deliveries: OrderedDict[str, None] = OrderedDict()
        self._floor_recorded_deliveries: OrderedDict[str, str] = OrderedDict(self._checkpoint.pr_ops_floored_deliveries)
        self._repo_poll_cursor = 0
        self._clock = clock if clock is not None else time.time
        self._fetch_files_metadata = fetch_files_metadata
        self._fetch_comments_metadata = fetch_comments_metadata
        self._dispatcher: TaskDispatcher = (
            dispatcher if dispatcher is not None else InlineTaskDispatcher(self.execute_task)
        )
        self._head_locks_guard = threading.Lock()
        self._head_locks: dict[tuple[str, str], _RefCountedLock] = {}
        self._repo_inventory_locks_guard = threading.Lock()
        self._repo_inventory_locks: dict[str, threading.Lock] = {}
        self._open_pulls_cache: dict[str, tuple[str, tuple[Mapping[str, Any], ...]]] = {}
        self._workflow_meta_lock = threading.Lock()
        self._workflow_meta_cache: OrderedDict[tuple[str, int], tuple[Mapping[str, Any] | None, float | None]] = OrderedDict()
        with self._checkpoint_lock:
            self._prune_checkpoint_bounds_locked()
            if self._checkpoint.etags:
                self._client.load_etags(dict(self._checkpoint.etags))

    def _prune_checkpoint_bounds_locked(self) -> None:
        """Enforce bounded FIFO retention on checkpoint PR head/verdict maps."""

        max_entries = self._max_checkpoint_pr_entries
        while len(self._checkpoint.pr_heads) > max_entries:
            oldest_key = next(iter(self._checkpoint.pr_heads))
            self._checkpoint.pr_heads.pop(oldest_key, None)
        while len(self._checkpoint.last_verdicts) > max_entries:
            oldest_key = next(iter(self._checkpoint.last_verdicts))
            self._checkpoint.last_verdicts.pop(oldest_key, None)
        while len(self._pr_poll_freshness) > max_entries:
            self._pr_poll_freshness.popitem(last=False)
        for cache in (self._pr_ops_last_heads, self._pr_ops_last_bases, self._pr_ops_base_floors, self._floor_recorded_deliveries):
            while len(cache) > max_entries:
                cache.popitem(last=False)

    def _record_pr_freshness_locked(
        self,
        slug: str,
        pr_number: int,
        head_sha: str,
        updated_at: str,
        state: str,
    ) -> None:
        if not head_sha:
            return
        pr_key = f"{slug}#{pr_number}"
        self._pr_poll_freshness.pop(pr_key, None)
        self._pr_poll_freshness[pr_key] = (
            head_sha.lower(),
            str(updated_at or ""),
            str(state or "").lower(),
            self._clock(),
        )
        self._prune_checkpoint_bounds_locked()

    def _set_pr_head_locked(self, slug: str, pr_number: int, head_sha: str) -> None:
        if not head_sha:
            return
        pr_key = f"{slug}#{pr_number}"
        self._checkpoint.pr_heads.pop(pr_key, None)
        self._checkpoint.pr_heads[pr_key] = head_sha
        self._prune_checkpoint_bounds_locked()

    def _set_pr_verdict_locked(self, slug: str, pr_number: int, verdict: GateVerdict) -> None:
        pr_key = f"{slug}#{pr_number}"
        self._checkpoint.last_verdicts.pop(pr_key, None)
        self._checkpoint.last_verdicts[pr_key] = {
            "head_sha": verdict.head_sha,
            "state": verdict.state,
            "description": verdict.description,
            "updated_at": _utc_iso(self._clock()),
        }
        self._prune_checkpoint_bounds_locked()

    def _replace_repo_open_prs_locked(self, slug: str, open_pr_numbers: Sequence[int]) -> None:
        open_set = {num for num in open_pr_numbers if type(num) is int and num > 0}
        self._checkpoint.open_prs_by_repo[slug] = sorted(open_set)
        prefix = f"{slug}#"
        active_keys = {f"{prefix}{num}" for num in open_set}
        for stale_key in [
            key
            for key in self._checkpoint.pr_heads
            if key.startswith(prefix) and key not in active_keys
        ]:
            self._checkpoint.pr_heads.pop(stale_key, None)
        for stale_key in [
            key
            for key in self._pr_poll_freshness
            if key.startswith(prefix) and key not in active_keys
        ]:
            self._pr_poll_freshness.pop(stale_key, None)
        for stale_key in [
            key
            for key in self._checkpoint.last_verdicts
            if key.startswith(prefix) and key not in active_keys
        ]:
            self._checkpoint.last_verdicts.pop(stale_key, None)

    @contextmanager
    def _head_coordination_lock(self, slug: str, head_sha: str) -> Iterator[None]:
        """Acquire a ref-counted per-(repo, head_sha) lock spanning evaluation and publication."""

        key = (slug, head_sha.lower())
        with self._head_locks_guard:
            entry = self._head_locks.get(key)
            if entry is None:
                entry = _RefCountedLock()
                self._head_locks[key] = entry
            entry.waiters += 1
        entry.lock.acquire()
        try:
            yield
        finally:
            entry.lock.release()
            with self._head_locks_guard:
                entry.waiters -= 1
                if entry.waiters == 0 and self._head_locks.get(key) is entry:
                    del self._head_locks[key]

    def _get_repo_inventory_lock(self, slug: str) -> threading.Lock:
        with self._repo_inventory_locks_guard:
            lock = self._repo_inventory_locks.get(slug)
            if lock is None:
                lock = threading.Lock()
                self._repo_inventory_locks[slug] = lock
            return lock

    def _fetch_authoritative_open_pulls(
        self,
        slug: str,
        *,
        force: bool = False,
        include_pr_number: int | None = None,
    ) -> tuple[tuple[Mapping[str, Any], ...], bool, str | None]:
        """Fetch or conditionally revalidate the single authoritative open-PR inventory.

        Pairs each cached open-PR inventory strictly with its own ETag under a per-repo
        lock, only reusing a cached inventory when its paired ETag is validated by
        ``304 Not Modified``. On every ``200 OK`` refresh (from ``poll_once``,
        commit-level webhooks, or shared-HEAD peer discovery), atomically updates both
        the paired ``(etag, open_pulls)`` cache and ``checkpoint.open_prs_by_repo`` /
        ``pr_heads`` / ``last_seen_updated_at``.
        """

        pulls_etag_path = self._client.open_pulls_etag_path(slug)
        with self._get_repo_inventory_lock(slug):
            cached_entry = self._open_pulls_cache.get(slug)
            client_etag = self._client.get_cached_etag(pulls_etag_path)
            has_paired_cache = (
                cached_entry is not None
                and bool(cached_entry[0])
                and client_etag == cached_entry[0]
            )
            use_conditional = (not force) and has_paired_cache
            pulls, not_modified, etag = self._client.list_open_pulls(
                slug,
                use_etag=use_conditional,
                update_etag=True,
            )
            if not_modified and has_paired_cache and cached_entry is not None:
                return cached_entry[1], True, etag or cached_entry[0]

            if not_modified:
                # Never pair a 304 response with a missing or mismatched inventory.
                pulls, not_modified, etag = self._client.list_open_pulls(
                    slug,
                    use_etag=False,
                    update_etag=True,
                )

            fresh_tuple = tuple(pulls)
            cleaned_etag = str(etag or "").strip()
            if cleaned_etag:
                self._open_pulls_cache[slug] = (cleaned_etag, fresh_tuple)
            else:
                self._open_pulls_cache.pop(slug, None)

            open_pr_numbers: list[int] = []
            pr_heads: list[tuple[int, str]] = []
            latest_updated = ""
            for pr in fresh_tuple:
                pr_num = pr.get("number")
                if type(pr_num) is not int or pr_num <= 0:
                    continue
                open_pr_numbers.append(pr_num)
                pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
                if pr_head:
                    pr_heads.append((pr_num, pr_head))
                updated_at = str(pr.get("updated_at") or "")
                if updated_at > latest_updated:
                    latest_updated = updated_at
            if include_pr_number is not None and include_pr_number > 0:
                open_pr_numbers.append(include_pr_number)

            with self._checkpoint_lock:
                self._replace_repo_open_prs_locked(slug, open_pr_numbers)
                for pr_num, pr_head in pr_heads:
                    self._set_pr_head_locked(slug, pr_num, pr_head)
                if latest_updated > self._checkpoint.last_seen_updated_at.get(slug, ""):
                    self._checkpoint.last_seen_updated_at[slug] = latest_updated

            return fresh_tuple, False, etag

    def _discover_shared_head_peer_nums(
        self,
        slug: str,
        primary_pr_number: int,
        target_sha: str,
        *,
        primary_base_ref: str = "",
    ) -> tuple[set[int], dict[int, str], set[int]]:
        associated_pulls = self._client.list_pulls_for_commit(slug, target_sha)
        peer_nums_set: set[int] = set()
        discovered_peer_bases: dict[int, str] = {}
        discovered_peer_drifted: set[int] = set()
        has_non_open_or_merged = False
        primary_seen_open = False
        for pr in associated_pulls:
            pr_num = pr.get("number")
            if type(pr_num) is not int or pr_num <= 0:
                continue
            pr_state = str(pr.get("state") or "").lower()
            if pr_state != "open" or bool(pr.get("merged_at")):
                has_non_open_or_merged = True
                continue
            pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
            if pr_head == target_sha:
                if pr_num == primary_pr_number:
                    primary_seen_open = True
                    if primary_base_ref and (pb := self._pr_base_ref(pr)) and pb != primary_base_ref:
                        self._record_observed_base_drift(f"{slug}#{primary_pr_number}", primary_base_ref, pb)
                else:
                    peer_nums_set.add(pr_num)
                    if pb := self._pr_base_ref(pr):
                        if (prev_pb := discovered_peer_bases.get(pr_num)) and prev_pb != pb:
                            discovered_peer_drifted.add(pr_num)
                        discovered_peer_bases[pr_num] = pb

        with self._get_repo_inventory_lock(slug):
            cached_entry = self._open_pulls_cache.get(slug)
            if cached_entry is not None:
                for pr in cached_entry[1]:
                    pr_num = pr.get("number")
                    if type(pr_num) is not int or pr_num <= 0 or pr_num == primary_pr_number:
                        continue
                    if str(pr.get("state") or "").lower() != "open":
                        continue
                    pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
                    if pr_head == target_sha:
                        peer_nums_set.add(pr_num)

        if has_non_open_or_merged or not primary_seen_open:
            live_pulls, _, _ = self._fetch_authoritative_open_pulls(
                slug,
                include_pr_number=primary_pr_number,
            )
            for pr in live_pulls:
                pr_num = pr.get("number")
                if type(pr_num) is not int or pr_num <= 0:
                    continue
                if str(pr.get("state") or "").lower() != "open":
                    continue
                pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
                if pr_head == target_sha:
                    if pr_num == primary_pr_number:
                        if primary_base_ref and (pb := self._pr_base_ref(pr)) and pb != primary_base_ref:
                            self._record_observed_base_drift(f"{slug}#{primary_pr_number}", primary_base_ref, pb)
                    else:
                        peer_nums_set.add(pr_num)
                        if pb := self._pr_base_ref(pr):
                            if (prev_pb := discovered_peer_bases.get(pr_num)) and prev_pb != pb:
                                discovered_peer_drifted.add(pr_num)
                            discovered_peer_bases[pr_num] = pb
        return peer_nums_set, discovered_peer_bases, discovered_peer_drifted

    def _collect_live_shared_head_peer_verdicts(
        self,
        slug: str,
        primary_pr_number: int,
        head_sha: str,
        *,
        out_peer_snapshots: dict[int, tuple[Mapping[str, Any], int]] | None = None,
        primary_base_ref: str = "",
    ) -> tuple[list[GateVerdict], list[str]]:
        """Resolve ALL live open peer PRs sharing ``head_sha`` and evaluate each freshly.

        Uses ``GET /repos/{owner}/{repo}/commits/{head_sha}/pulls`` (O(1) live-fresh
        lookup requiring only ``pull_requests: read``) for normal unmerged feature
        commits. If GitHub returns any merged/closed PR or omits ``primary_pr_number``
        (which GitHub's ``/commits/{sha}/pulls`` endpoint does for commits already on
        the default branch), falls back to the authoritative open-PR inventory via
        ``_fetch_authoritative_open_pulls()`` so open PRs targeting release or
        maintenance branches are never omitted. Every discovered peer PR is fetched
        and revalidated live via ``get_pull_request``. Returns
        ``(peer_verdicts, incomplete_reasons)`` where any non-empty
        ``incomplete_reasons`` signals callers MUST withhold ``success`` (fail closed).
        """

        target_sha = head_sha.lower()
        try:
            peer_nums_set, discovered_peer_bases, discovered_peer_drifted = self._discover_shared_head_peer_nums(
                slug,
                primary_pr_number,
                target_sha,
                primary_base_ref=primary_base_ref,
            )
        except _FATAL_AUTH_ERRORS:
            raise
        except (GitHubAPIError, GitHubAppAuthError) as exc:
            return [], [f"peer_discovery: {_transient_error_label(exc)}"]

        peer_verdicts: list[GateVerdict] = []
        incomplete_peers: list[str] = []
        for peer_num in sorted(peer_nums_set):
            try:
                peer_pr = self._client.get_pull_request(slug, peer_num)
            except _FATAL_AUTH_ERRORS:
                raise
            except (GitHubAPIError, GitHubAppAuthError) as exc:
                incomplete_peers.append(f"#{peer_num}: {_transient_error_label(exc)}")
                continue
            if peer_pr is None:
                incomplete_peers.append(f"#{peer_num}: missing_snapshot")
                continue
            if str(peer_pr.get("state") or "").lower() != "open":
                self._forget_open_pr(slug, peer_num)
                continue
            self._remember_open_pr(slug, peer_num)
            live_peer_head = str((peer_pr.get("head") or {}).get("sha") or "").lower()
            if not live_peer_head:
                incomplete_peers.append(f"#{peer_num}: missing_head_sha")
                continue
            with self._checkpoint_lock:
                self._set_pr_head_locked(slug, peer_num, live_peer_head)
            if live_peer_head != target_sha:
                continue
            peer_verdict: GateVerdict | None = None
            peer_drifted = False
            peer_base_drifted = peer_num in discovered_peer_drifted
            peer_discovered_base = discovered_peer_bases.get(peer_num, "")
            peer_key = f"{slug}#{peer_num}"
            if self._client.profile.allows_pr_ops and self.repo_publish_mode(slug) == "active":
                peer_live_base = self._pr_base_ref(peer_pr)
                known_pol = self._repo_policies.get(slug)
                if not (known_pol is not None and known_pol.gate_publisher_explicit and known_pol.gate_publisher != "cloud_app"):
                    if peer_discovered_base and peer_live_base and peer_discovered_base != peer_live_base:
                        self._record_observed_base_drift(peer_key, peer_discovered_base, peer_live_base)
                        peer_base_drifted = True
                    elif peer_base_drifted:
                        with self._checkpoint_lock:
                            self._merge_pr_ops_transition_locked(peer_key, event_action="edited", previous_head_sha=None, previous_base_ref=None, base_ref_changed=True, label_name=None)
                peer_discovered_base = ""
            for _peer_attempt in range(MAX_HEAD_RACE_RETRIES):
                peer_drifted = False
                peer_override_drifted = False
                with self._checkpoint_lock:
                    peer_seq_start = self._pr_ops_transition_seq.get(peer_key, 0)
                try:
                    peer_cfg_holder: list[Mapping[str, Any] | None] = [None]
                    peer_snapshot = self._build_snapshot(slug, peer_pr, out_repo_config=peer_cfg_holder)
                    peer_lineage_verdict: GateVerdict | None = None
                    peer_bc = False
                    peer_ops_enabled = self._client.profile.allows_pr_ops and self.repo_publish_mode(slug) == "active" and not (peer_snapshot.repo_policy is not None and peer_snapshot.repo_policy.gate_publisher_explicit and peer_snapshot.repo_policy.gate_publisher != "cloud_app")
                    peer_pr_ops_checked = False
                    if peer_ops_enabled:
                        if peer_cfg_holder[0] is None:
                            if peer_snapshot.repo_policy is None or peer_snapshot.repo_policy.policy_error is None:
                                peer_lineage_verdict = GateVerdict(repo=slug, pr_number=peer_num, head_sha=peer_snapshot.head_sha, state="pending", context=GATE_STATUS_CONTEXT, description=f"Withheld gate status for {peer_snapshot.head_sha[:7]}: PR ops config missing."[:140], reasons=("pr_ops_config_missing",))
                        else:
                            peer_pr_ops_checked = True
                            peer_commits, peer_full_comments = self._extract_verified_commit_messages(slug, peer_num, peer_pr, peer_snapshot.head_sha, peer_cfg_holder[0]), peer_snapshot.comments
                            with self._checkpoint_lock:
                                peer_prev_base = str(self._pr_ops_last_bases.get(peer_key) or "").strip()
                                peer_pending = self._pending_pr_ops_transitions.get(peer_key)
                            peer_bc = bool(peer_base_drifted or (peer_prev_base and peer_snapshot.base_ref and peer_prev_base != peer_snapshot.base_ref) or (peer_pending and (peer_pending.get("base_ref_changed") or peer_pending.get("previous_base_ref"))))
                            peer_snapshot = self._filter_stale_audits_after_base_change(slug, peer_num, peer_snapshot, base_changed=peer_bc, force_drop=peer_bc)
                            peer_snapshot, peer_lineage_verdict = self._apply_verified_lineage(slug, peer_num, snapshot=peer_snapshot, full_comments=peer_full_comments, repo_cfg=peer_cfg_holder[0], commit_messages=peer_commits, publish_context=GATE_STATUS_CONTEXT)
                    confirmed_peer = self._client.get_pull_request(slug, peer_num)
                    if peer_ops_enabled and confirmed_peer is not None and str(confirmed_peer.get("state") or "").lower() == "open":
                        if self._record_observed_base_drift(peer_key, self._pr_base_ref(peer_pr), self._pr_base_ref(confirmed_peer)):
                            peer_base_drifted = True
                    if (
                        peer_snapshot.invalid_gate_override_reason is None
                        and self._gate_override_label
                        and peer_snapshot.owner_logins
                        and any(lbl.strip().lower() == self._gate_override_label for lbl in peer_snapshot.labels)
                    ):
                        peer_override_drifted = not has_exact_head_owner_gate_override(
                            self._client.list_issue_timeline(slug, peer_num),
                            labels=peer_snapshot.labels,
                            head_sha=peer_snapshot.head_sha,
                            owner_logins=peer_snapshot.owner_logins,
                            override_label=self._gate_override_label,
                            pr_author=peer_snapshot.author,
                            repo=peer_snapshot.repo,
                        )
                except _FATAL_AUTH_ERRORS:
                    raise
                except (GitHubAPIError, GitHubAppAuthError, ValueError) as exc:
                    incomplete_peers.append(f"#{peer_num}: {_transient_error_label(exc) if isinstance(exc, (GitHubAPIError, GitHubAppAuthError)) else 'pr_ops_error'}")
                    peer_verdict = None
                    break
                if confirmed_peer is None:
                    incomplete_peers.append(f"#{peer_num}: missing_snapshot")
                    peer_verdict = None
                    break
                if str(confirmed_peer.get("state") or "").lower() != "open":
                    self._forget_open_pr(slug, peer_num)
                    peer_verdict = None
                    break
                confirmed_peer_head = str(
                    (confirmed_peer.get("head") or {}).get("sha") or ""
                ).lower()
                if not confirmed_peer_head:
                    incomplete_peers.append(f"#{peer_num}: missing_head_sha")
                    peer_verdict = None
                    break
                if confirmed_peer_head != target_sha:
                    with self._checkpoint_lock:
                        self._set_pr_head_locked(slug, peer_num, confirmed_peer_head)
                    peer_verdict = None
                    break
                if peer_override_drifted or _pr_metadata_fingerprint(confirmed_peer) != _pr_metadata_fingerprint(peer_pr):
                    peer_pr = confirmed_peer
                    peer_drifted = True
                    continue
                if peer_pr_ops_checked:
                    with self._checkpoint_lock:
                        peer_seq_now = self._pr_ops_transition_seq.get(f"{slug}#{peer_num}", 0)
                        pt_after = self._pending_pr_ops_transitions.get(f"{slug}#{peer_num}")
                    if peer_seq_now != peer_seq_start or (not peer_bc and pt_after and (pt_after.get("base_ref_changed") or pt_after.get("previous_base_ref"))):
                        peer_pr = confirmed_peer
                        peer_drifted = True
                        continue
                peer_verdict = peer_lineage_verdict if peer_lineage_verdict is not None else self._evaluator(peer_snapshot)
                if out_peer_snapshots is not None:
                    out_peer_snapshots[peer_num] = (confirmed_peer, peer_seq_start)
                break
            if peer_drifted:
                incomplete_peers.append(f"#{peer_num}: metadata_drifted")
                continue
            if peer_verdict is None:
                continue
            with self._checkpoint_lock:
                self._set_pr_verdict_locked(slug, peer_num, peer_verdict)
            peer_verdicts.append(peer_verdict)
        return peer_verdicts, incomplete_peers

    @property
    def client(self) -> GitHubAppClient:
        return self._client

    @property
    def checkpoint(self) -> ReconciliationCheckpoint:
        return self._checkpoint

    @property
    def deduplicator(self) -> DeliveryDeduplicator:
        return self._deduplicator

    @property
    def coordinator(self) -> EvaluationCoordinator:
        return self._coordinator

    @property
    def dispatcher(self) -> TaskDispatcher:
        return self._dispatcher

    def invalidate_poll_freshness(self, repo: str, pr_number: int | None = None) -> None:
        slug = normalize_repo_slug(repo)
        with self._checkpoint_lock:
            keys = (f"{slug}#{pr_number}",) if pr_number is not None else tuple(k for k in self._pr_poll_freshness if k.startswith(f"{slug}#"))
            for key in keys:
                if (prev := self._pr_poll_freshness.get(key)) is not None:
                    self._pr_poll_freshness[key] = (prev[0], prev[1], "error", prev[3])

    @property
    def trusted_audit_app_slugs(self) -> tuple[str, ...]:
        return self._trusted_audit_app_slugs

    @property
    def trusted_audit_creators(self) -> tuple[str, ...]:
        return self._trusted_audit_creators

    @property
    def owner_logins(self) -> tuple[str, ...]:
        return self._owner_logins

    @property
    def repo_modes(self) -> dict[str, str]:
        return dict(self._repo_modes)

    @property
    def shadow_status_context(self) -> str | None:
        return self._shadow_status_context

    def repo_publish_mode(self, repo: str) -> str:
        return self._repo_modes.get(normalize_repo_slug(repo), "shadow")

    def publish_context_for_repo(self, repo: str) -> str | None:
        if not self._client.profile.mutations_enabled:
            return None
        return GATE_STATUS_CONTEXT if self.repo_publish_mode(repo) == "active" else self._shadow_status_context

    def handle_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> WebhookHandleResult:
        """Verify, deduplicate, allowlist-check, and dispatch one webhook event."""

        if not self._webhook_secret:
            raise ValueError("webhook_secret is required to handle inbound webhooks")

        event: WebhookEvent = parse_webhook_event(
            headers,
            raw_body,
            secret=self._webhook_secret,
            now=self._clock(),
        )

        # 1. Delivery-level deduplication keyed strictly on X-GitHub-Delivery.
        if self._deduplicator.check_and_record(event.delivery_id):
            return WebhookHandleResult(
                status="duplicate_delivery",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
                pr_number=event.pr_number,
            )

        if event.event_type == "ping":
            return WebhookHandleResult(
                status="ping_ok",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
            )

        # 2. Installation revocation / suspension / repo-removal signal.
        if event.event_type in INSTALLATION_LIFECYCLE_EVENTS:
            if (
                event.installation_id is None
                or event.installation_id == self._client.token_provider.config.installation_id
            ):
                diagnostic = self._client.token_provider.record_installation_event(
                    event.action,
                    removed_repositories=event.removed_repositories,
                )
                if diagnostic is not None:
                    return WebhookHandleResult(
                        status="halted",
                        delivery_id=event.delivery_id,
                        event_type=event.event_type,
                        owner_action=diagnostic,
                    )
            return WebhookHandleResult(
                status="ignored_event",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
            )

        if event.event_type not in SUPPORTED_RECONCILE_EVENTS:
            return WebhookHandleResult(
                status="ignored_event",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
            )

        # 3. Strict repository allowlist enforcement (fail closed).
        if not event.repo_full_name or not self._client.allowlist.contains(event.repo_full_name):
            return WebhookHandleResult(
                status="repository_not_allowed",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
                pr_number=event.pr_number,
            )

        # 4. If already halted on revocation/auth failure, stop without dispatching.
        if self._client.token_provider.is_halted:
            return WebhookHandleResult(
                status="halted",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
                pr_number=event.pr_number,
                owner_action=self._client.token_provider.owner_action,
            )

        if event.pr_number is None and event.head_sha is None:
            return WebhookHandleResult(
                status="ignored_non_pr_event",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
            )

        task_action = event.action if (event.event_type == "pull_request" and event.action in SUPPORTED_PR_OPS_ACTIONS) else None
        task = ReconciliationTask.create(
            repo=event.repo_full_name,
            repo_id=event.repo_id,
            pr_number=event.pr_number,
            head_sha=event.head_sha,
            source="webhook",
            delivery_id=event.delivery_id,
            event_action=task_action,
            previous_head_sha=event.previous_head_sha,
            previous_base_ref=event.previous_base_ref,
            label_name=event.label_name,
            event_updated_at=event.event_updated_at,
            now=self._clock(),
        )
        if task_action is not None and event.pr_number is not None and self._client.profile.allows_pr_ops and self.repo_publish_mode(event.repo_full_name) == "active" and not isinstance(self._dispatcher, HttpCallbackTaskDispatcher):
            wh_pr_key = f"{normalize_repo_slug(event.repo_full_name)}#{event.pr_number}"
            with self._checkpoint_lock:
                already_floored = bool(event.delivery_id) and self._floor_recorded_deliveries.get(event.delivery_id) == wh_pr_key
                self._merge_pr_ops_transition_locked(
                    wh_pr_key,
                    event_action=task_action,
                    previous_head_sha=event.previous_head_sha,
                    previous_base_ref=None if already_floored else event.previous_base_ref,
                    base_ref_changed=bool(event.previous_base_ref),
                    label_name=event.label_name,
                    floor_recorded=already_floored,
                    delivery_ids=(event.delivery_id,) if event.delivery_id else (),
                    event_updated_at=event.event_updated_at,
                )
                if event.delivery_id:
                    self._recorded_transition_deliveries[event.delivery_id] = None
                    self._recorded_transition_deliveries.move_to_end(event.delivery_id)
                    while len(self._recorded_transition_deliveries) > self._max_checkpoint_pr_entries:
                        self._recorded_transition_deliveries.popitem(last=False)
        try:
            receipt = self._dispatcher.dispatch(task)
            if not receipt.accepted:
                raise TaskDispatchError(
                    f"webhook task dispatch rejected (mode={receipt.mode}, task_id={receipt.task_id})"
                )
        except BaseException:
            # Do not permanently suppress a failed or rejected webhook delivery so retries succeed.
            self._deduplicator.forget(event.delivery_id)
            self.invalidate_poll_freshness(event.repo_full_name, event.pr_number)
            raise

        # Surface incomplete or halted inline reconciliations instead of swallowing them
        # as HTTP 200 "dispatched" with the delivery permanently deduplicated.
        if receipt.mode == "inline" and isinstance(receipt.result, list):
            inline_results = [
                item for item in receipt.result if isinstance(item, PrReconcileResult)
            ]
            halted_item = next(
                (item for item in inline_results if item.status == "halted"),
                None,
            )
            if halted_item is not None:
                self._deduplicator.forget(event.delivery_id)
                return WebhookHandleResult(
                    status="halted",
                    delivery_id=event.delivery_id,
                    event_type=event.event_type,
                    repo=event.repo_full_name,
                    pr_number=event.pr_number,
                    dispatch_receipt=receipt,
                    owner_action=(
                        halted_item.owner_action or self._client.token_provider.owner_action
                    ),
                )
            incomplete_item = next(
                (item for item in inline_results if item.status in {"error", "head_moving"}),
                None,
            )
            if incomplete_item is not None:
                self._deduplicator.forget(event.delivery_id)
                detail = f" ({incomplete_item.error})" if incomplete_item.error else ""
                raise TaskDispatchError(
                    f"inline webhook reconciliation incomplete: "
                    f"status={incomplete_item.status}{detail}"
                )

        return WebhookHandleResult(
            status="dispatched",
            delivery_id=event.delivery_id,
            event_type=event.event_type,
            repo=event.repo_full_name,
            pr_number=event.pr_number,
            dispatch_receipt=receipt,
            owner_action=self._client.token_provider.owner_action,
        )

    def execute_task(self, task: ReconciliationTask) -> list[PrReconcileResult]:
        """Execute a reconciliation task (invoked inline or by a worker callback)."""

        slug = self._client.allowlist.assert_allowed(task.repo)
        if task.pr_number is not None:
            result = self.reconcile_pr(
                slug,
                task.pr_number,
                repo_id=task.repo_id,
                expected_head_sha=task.head_sha,
                source=task.source,
                delivery_id=task.delivery_id,
                event_action=task.event_action,
                previous_head_sha=task.previous_head_sha,
                previous_base_ref=task.previous_base_ref,
                base_ref_changed=bool(task.previous_base_ref),
                label_name=task.label_name,
                event_updated_at=task.event_updated_at,
            )
            return [result]

        # Commit-level webhook without PR number (e.g., status/workflow_run): find matching open PRs.
        try:
            pulls, _, _ = self._fetch_authoritative_open_pulls(slug)
        except (InstallationRevokedError, InstallationPermissionError, MutationsHaltedError) as exc:
            return [
                PrReconcileResult(
                    repo=slug,
                    pr_number=0,
                    head_sha=task.head_sha or "",
                    source=task.source,
                    profile=self._client.profile.name,
                    status="halted",
                    owner_action=exc.diagnostic,
                )
            ]

        results: list[PrReconcileResult] = []
        for pr in pulls:
            pr_num = pr.get("number")
            pr_sha = str((pr.get("head") or {}).get("sha") or "").lower()
            if type(pr_num) is not int or pr_num <= 0:
                continue
            if task.head_sha and pr_sha != task.head_sha.lower():
                continue
            results.append(
                self.reconcile_pr(
                    slug,
                    pr_num,
                    repo_id=task.repo_id,
                    expected_head_sha=task.head_sha,
                    source=task.source,
                    delivery_id=task.delivery_id,
                )
            )
        return results

    def _build_snapshot(
        self,
        slug: str,
        pr_payload: Mapping[str, Any],
        *,
        out_repo_config: list[Mapping[str, Any] | None] | None = None,
    ) -> PullRequestSnapshot:
        pr_number = int(pr_payload["number"])
        head_obj = pr_payload.get("head") or {}
        base_obj = pr_payload.get("base") or {}
        repo_obj = base_obj.get("repo") or {}
        raw_repo_id = repo_obj.get("id")
        repo_id = raw_repo_id if type(raw_repo_id) is int and raw_repo_id > 0 else None
        default_branch = str(repo_obj.get("default_branch") or "")
        raw_repo_private = repo_obj.get("private")
        repo_private = raw_repo_private if type(raw_repo_private) is bool else None
        head_sha = str(head_obj.get("sha") or "").lower()
        labels = tuple(
            str(item.get("name") or "")
            for item in (pr_payload.get("labels") or [])
            if isinstance(item, Mapping) and item.get("name")
        )
        check_runs = tuple(self._client.list_check_runs(slug, head_sha))
        commit_statuses = tuple(self._client.list_commit_statuses(slug, head_sha))

        changed_files: tuple[ChangedFileMetadata, ...] | None = None
        changed_files_incomplete = False
        if self._fetch_files_metadata:
            raw_declared_count = pr_payload.get("changed_files")
            declared_changed_files = (
                raw_declared_count
                if type(raw_declared_count) is int and raw_declared_count >= 0
                else None
            )
            raw_files = self._client.list_pull_files_metadata(slug, pr_number)
            parsed_files: list[ChangedFileMetadata] = []
            for item in raw_files:
                if not isinstance(item, Mapping) or not item.get("filename"):
                    continue
                additions = item.get("additions")
                deletions = item.get("deletions")
                has_counts = _as_non_negative_int(additions) is not None and _as_non_negative_int(deletions) is not None
                raw_prev = item.get("previous_filename")
                previous_filename = (
                    raw_prev.strip() if isinstance(raw_prev, str) and raw_prev.strip() else None
                )
                parsed_files.append(
                    ChangedFileMetadata(
                        filename=str(item["filename"]),
                        status=str(item.get("status") or "modified").strip().lower(),
                        additions=additions if type(additions) is int and additions >= 0 else 0,
                        deletions=deletions if type(deletions) is int and deletions >= 0 else 0,
                        previous_filename=previous_filename,
                        has_line_counts=has_counts,
                    )
                )
            # Fail closed when PR changed_files count is missing/invalid, exceeds GitHub's
            # 3,000-file API cap, or does not match the fetched changed-file inventory exactly.
            if (
                declared_changed_files is None
                or declared_changed_files > GITHUB_PULL_FILES_API_CAP
                or len(parsed_files) != declared_changed_files
            ):
                changed_files = None
                changed_files_incomplete = True
            else:
                changed_files = tuple(parsed_files)

        comments: tuple[Mapping[str, Any], ...] = ()
        if self._fetch_comments_metadata or (self._client.profile.allows_pr_ops and self.repo_publish_mode(slug) == "active"):
            comments = tuple(self._client.list_issue_comments(slug, pr_number))

        publication_runs: dict[int, Mapping[str, Any]] = {}
        if self._client.actions_read_enabled and comments and repo_id is not None:
            # GitHub returns issue comments oldest-first; collect parsed publication
            # candidates and prioritize the most recent distinct workflow run_ids first
            # before applying the bounded per-PR fetch cap.
            pub_candidates: list[tuple[tuple[int, int, int], int]] = []
            for idx in range(len(comments) - 1, -1, -1):
                comment = comments[idx]
                author = str(((comment.get("user") or {}).get("login")) or "").strip().lower()
                if author != "github-actions[bot]":
                    continue
                parsed = _parse_publication_comment_binding(
                    comment,
                    repo_id=repo_id,
                    pr_number=pr_number,
                    head_sha=head_sha,
                )
                if parsed is None:
                    continue
                marker, run_id, comment_id, _wf_sha = parsed
                created_at = marker.get("created_at") if type(marker.get("created_at")) is int else 0
                pub_candidates.append(((created_at, comment_id, idx), run_id))

            pub_candidates.sort(key=lambda item: item[0], reverse=True)
            seen_run_ids: set[int] = set()
            for _sort_key, run_id in pub_candidates:
                if run_id in seen_run_ids or len(seen_run_ids) >= _MAX_PUBLICATION_RUNS_PER_PR:
                    continue
                seen_run_ids.add(run_id)
                try:
                    publication_runs[run_id] = self._client.get_publication_workflow_run(
                        slug, run_id
                    )
                except GitHubAPIError as exc:
                    if exc.status == 404:
                        continue
                    raise

        verified_check_workflows: dict[tuple[int, int], str] = {}
        verified_housekeeping_passing_workflows: dict[int, int | None] = {}
        verified_non_housekeeping_workflows: dict[int, int | None] = {}
        base_branch, pr_created_at = str(base_obj.get("ref") or "").strip(), str(pr_payload.get("created_at") or "").strip()
        pr_head_ref = str(head_obj.get("ref") or "").strip()
        pr_head_repo = head_obj.get("repo")
        pr_head_repo_ok = isinstance(pr_head_repo, Mapping) and pr_head_repo.get("id") == repo_id
        commit_pulls_cache: list[Sequence[Mapping[str, Any]] | None] = []
        hk_timeline_cache: list[Sequence[Mapping[str, Any]] | None] = []
        if self._client.actions_read_enabled and repo_id is not None:
            hk_run_priority: dict[int, int] = {}
            for run in check_runs:
                run_sha = str(run.get("head_sha") or "").strip().lower()
                if run_sha and run_sha != head_sha:
                    continue
                app_obj = run.get("app")
                if not isinstance(app_obj, Mapping) or str(app_obj.get("slug") or "").strip().lower() != "github-actions":
                    continue
                if _INTERNAL_HOUSEKEEPING_CHECK_RE.fullmatch(str(run.get("name") or "").strip().lower()) is None:
                    continue
                rid = _extract_actions_run_id(run, slug)
                if rid is None:
                    continue
                suite_obj = run.get("check_suite")
                raw_run_suite = suite_obj.get("id") if isinstance(suite_obj, Mapping) else None
                run_st = str(run.get("status") or "").lower()
                run_conc = str(run.get("conclusion") or "").lower()
                is_passing = run_st == "completed" and run_conc in PASSING_CHECK_CONCLUSIONS
                if not is_passing and (type(raw_run_suite) is not int or raw_run_suite <= 0):
                    continue
                prio = (
                    2
                    if is_passing
                    else (
                        0
                        if run_st == "completed" and run_conc in FAILING_CHECK_CONCLUSIONS
                        else 1
                    )
                )
                if rid not in hk_run_priority or prio < hk_run_priority[rid]:
                    hk_run_priority[rid] = prio
            # Prioritize failing/cancelled, then pending, then passing runs (newest-first per tier)
            # so >5 newer passing runs cannot starve verification of older non-passing runs.
            hk_run_ids = sorted(hk_run_priority, key=lambda rid: (hk_run_priority[rid], -rid))
            resolved_lookups = 0
            http_lookups = 0
            now_wf_ts = self._clock()
            initial_rl = self._client.last_rate_limit
            initial_remaining = (
                initial_rl.remaining if initial_rl is not None and initial_rl.remaining is not None else None
            )
            for rid in hk_run_ids:
                wf: Mapping[str, Any] | None = publication_runs.get(rid)
                cached = wf is not None
                if not cached:
                    with self._workflow_meta_lock:
                        entry = self._workflow_meta_cache.get((slug, rid))
                        if entry is not None:
                            cached_wf, expires_at = entry
                            if expires_at is not None and now_wf_ts >= expires_at:
                                self._workflow_meta_cache.pop((slug, rid), None)
                            else:
                                wf = cached_wf
                                self._workflow_meta_cache.move_to_end((slug, rid))
                                cached = True
                if not cached:
                    if (
                        resolved_lookups >= _MAX_PUBLICATION_RUNS_PER_PR
                        or http_lookups >= _MAX_PUBLICATION_RUNS_PER_PR * 2
                        or not self._has_housekeeping_lookup_headroom(
                            http_lookups, initial_remaining=initial_remaining
                        )
                    ):
                        continue
                    http_lookups += 1
                    try:
                        wf = self._client.get_workflow_run(slug, rid)
                    except _FATAL_AUTH_ERRORS:
                        raise
                    except (GitHubAPIError, GitHubAppAuthError) as exc:
                        if isinstance(exc, GitHubAPIError) and exc.status == 404:
                            with self._workflow_meta_lock:
                                self._workflow_meta_cache[(slug, rid)] = (
                                    None,
                                    self._clock() + _WORKFLOW_META_404_TTL_SECONDS,
                                )
                                self._workflow_meta_cache.move_to_end((slug, rid))
                                while len(self._workflow_meta_cache) > _MAX_WORKFLOW_META_CACHE_ENTRIES:
                                    self._workflow_meta_cache.popitem(last=False)
                        continue
                    resolved_lookups += 1
                    with self._workflow_meta_lock:
                        self._workflow_meta_cache[(slug, rid)] = (wf, None)
                        self._workflow_meta_cache.move_to_end((slug, rid))
                        while len(self._workflow_meta_cache) > _MAX_WORKFLOW_META_CACHE_ENTRIES:
                            self._workflow_meta_cache.popitem(last=False)
                if wf is None or wf.get("id") != rid:
                    continue
                wf_repo = wf.get("repository")
                wf_repo_ok = isinstance(wf_repo, Mapping) and (
                    str(wf_repo.get("full_name") or "").lower() == slug
                    and wf_repo.get("id") == repo_id
                )
                wf_path = str(wf.get("path") or "").strip()
                wf_head_sha = str(wf.get("head_sha") or "").strip().lower()
                raw_wf_suite = wf.get("check_suite_id")
                wf_suite_id = raw_wf_suite if type(raw_wf_suite) is int and raw_wf_suite > 0 else None
                if not wf_repo_ok or not wf_path:
                    continue
                if _INTERNAL_HOUSEKEEPING_WORKFLOW_RE.fullmatch(wf_path.lower()) is None:
                    verified_non_housekeeping_workflows[rid] = wf_suite_id
                    continue
                # Verified Code Mower housekeeping workflow: exclude passing checks from affirmative CI.
                verified_housekeeping_passing_workflows[rid] = wf_suite_id
                wf_event = str(wf.get("event") or "").strip().lower()
                event_ok = wf_event == "pull_request_target" or (wf_event == "pull_request" and _PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE.fullmatch(wf_path.lower()) is not None and isinstance(wf.get("head_repository"), Mapping) and wf["head_repository"].get("id") == repo_id and changed_files is not None and not changed_files_incomplete and not any(e.filename.strip().lower() == wf_path.lower() or (e.previous_filename or "").strip().lower() == wf_path.lower() for e in changed_files))
                # Only default-branch pull_request_target runs with a positive check_suite_id bound
                # to this exact PR/HEAD can suppress pending/failing housekeeping check runs.
                if (
                    wf_suite_id is None
                    or wf_head_sha != head_sha
                    or not default_branch
                    or base_branch != default_branch
                    or not event_ok
                ):
                    continue
                wf_prs = wf.get("pull_requests")

                def _prt_base_ok(entry: Any) -> bool:
                    if not isinstance(entry, Mapping):
                        return False
                    b = entry.get("base")
                    br = b.get("repo") if isinstance(b, Mapping) else None
                    return (
                        isinstance(b, Mapping)
                        and isinstance(br, Mapping)
                        and str(b.get("ref") or "").strip() == default_branch
                        and br.get("id") == repo_id
                    )

                wf_head_branch, wf_head_repo = str(wf.get("head_branch") or "").strip(), wf.get("head_repository")
                empty_prt_meta_ok = wf_event == "pull_request_target" and isinstance(wf_prs, list) and not wf_prs and pr_head_repo_ok and bool(pr_head_ref) and wf_head_branch == pr_head_ref and isinstance(wf_head_repo, Mapping) and wf_head_repo.get("id") == repo_id
                if empty_prt_meta_ok:
                    if not commit_pulls_cache:
                        http_lookups += int(can_pull := self._has_housekeeping_lookup_headroom(http_lookups, initial_remaining=initial_remaining))
                        commit_pulls_cache.append(policy_parity._safe_api(self._client.list_pulls_for_commit, slug, head_sha) if can_pull else None)
                    if commit_pulls_cache[0] and not hk_timeline_cache:
                        http_lookups += int(can_tl := self._has_housekeeping_lookup_headroom(http_lookups, initial_remaining=initial_remaining))
                        hk_timeline_cache.append(policy_parity._safe_api(self._client.list_issue_timeline, slug, pr_number) if can_tl else None)
                    hk_bc = "__unknown__" if (not hk_timeline_cache or hk_timeline_cache[0] is None) else policy_parity.latest_base_change_timestamp(hk_timeline_cache[0])
                    ep = commit_pulls_cache[0]
                    source_ok = isinstance(ep, list) and len(ep) == 1 and _prt_base_ok(ep[0]) and ep[0].get("number") == pr_number and isinstance(ep[0].get("head"), Mapping) and str(ep[0]["head"].get("sha") or "").strip().lower() == head_sha and policy_parity._wf_not_before_pr(wf.get("created_at"), pr_created_at) and policy_parity._after_base_change({"created_at": str(wf.get("created_at") or "")}, hk_bc)
                else:
                    source_ok = (
                        isinstance(wf_prs, list)
                        and bool(wf_prs)
                        and all(_prt_base_ok(entry) for entry in wf_prs)
                        and any(
                            entry.get("number") == pr_number
                            and isinstance(entry.get("head"), Mapping)
                            and str(entry["head"].get("sha") or "").strip().lower() == head_sha
                            for entry in wf_prs
                        )
                    )
                if source_ok:
                    verified_check_workflows[(rid, wf_suite_id)] = wf_path

        base_sha = str(base_obj.get("sha") or "").strip().lower()
        repo_policy, resolved_repo_cfg = self._resolve_repo_policy_and_config(slug, default_branch, repo_private=repo_private)
        if out_repo_config is not None:
            out_repo_config[:] = [resolved_repo_cfg]
        eff_owners = policy_parity.merge_decision_authorities(self._owner_logins, repo_policy.owner_logins if repo_policy is not None else ())
        eff_auth = self._decision_authorities if self._decision_authorities_override else (policy_parity.merge_decision_authorities(policy_parity.cm_decisions.decision_authorities_from_env(raw_ov)) if (raw_ov := os.environ.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE", "").strip()) else policy_parity.merge_decision_authorities(repo_policy.decision_authorities if repo_policy is not None else (), self._decision_authorities, eff_owners))
        base_touched, hist_wf_runs = (None if (changed_files is None or changed_files_incomplete) else frozenset(p.strip().lower() for e in changed_files for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if p.strip())), {}

        hist_commit_pulls, hist_lookups = {}, [0]

        def _verify_hist_hk(run_obj: Mapping[str, Any], target_sha: str, touched: frozenset[str] | None) -> tuple[str | None, bool, bool]:
            if repo_id is None or (rid := _extract_actions_run_id(run_obj, slug)) is None:
                return None, False, False
            sid = run_obj["check_suite"].get("id") if isinstance(run_obj.get("check_suite"), Mapping) else None
            wf = publication_runs[rid] if rid in publication_runs else (hist_wf_runs[rid] if rid in hist_wf_runs else (hist_wf_runs.setdefault(rid, self._fetch_cached_workflow_run(slug, rid, publication_runs)) if len(hist_wf_runs) < 48 else None))
            if wf is None or wf.get("id") != rid:
                return None, False, False
            is_empty_prt = str(wf.get("event") or "").strip().lower() == "pull_request_target" and isinstance(wf.get("pull_requests"), list) and not wf.get("pull_requests")
            if is_empty_prt and target_sha not in hist_commit_pulls:
                can_pull = self._has_housekeeping_lookup_headroom(hist_lookups[0], initial_remaining=None)
                hist_lookups[0] += int(can_pull)
                hist_commit_pulls[target_sha] = policy_parity._safe_api(self._client.list_pulls_for_commit, slug, target_sha) if can_pull else None
            cp = hist_commit_pulls.get(target_sha) if is_empty_prt else None
            if is_empty_prt and cp and not hk_timeline_cache:
                can_tl = self._has_housekeeping_lookup_headroom(hist_lookups[0], initial_remaining=None)
                hist_lookups[0] += int(can_tl)
                hk_timeline_cache.append(policy_parity._safe_api(self._client.list_issue_timeline, slug, pr_number) if can_tl else None)
            hk_bc = ("__unknown__" if (not hk_timeline_cache or hk_timeline_cache[0] is None) else policy_parity.latest_base_change_timestamp(hk_timeline_cache[0])) if is_empty_prt else ""
            return policy_parity.classify_housekeeping_workflow(wf, slug=slug, repo_id=repo_id, pr_number=pr_number, target_sha=target_sha, default_branch=default_branch, base_branch=base_branch, run_suite_id=sid if type(sid) is int and sid > 0 else None, touched_paths=touched, hk_wf_re=_INTERNAL_HOUSEKEEPING_WORKFLOW_RE, pr_hk_wf_re=_PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE, head_ref=pr_head_ref if pr_head_repo_ok else "", commit_pulls=cp, latest_base_change_at=hk_bc, pr_created_at=pr_created_at)

        pr_author = str((pr_payload.get("user") or {}).get("login") or "")
        owner_approved = False
        owner_changes_requested = False
        invalid_gate_override_reason: str | None = None
        if eff_owners:
            reviews = self._client.list_pull_reviews(slug, pr_number)
            owner_approved = has_exact_head_owner_approval(
                reviews,
                head_sha=head_sha,
                owner_logins=eff_owners,
            )
            owner_changes_requested = _has_owner_changes_requested(reviews, owner_logins=eff_owners)
        timeline: Sequence[Mapping[str, Any]] = ()
        if self._gate_override_label and any(lbl.strip().lower() == self._gate_override_label for lbl in labels):
            if not eff_owners:
                invalid_gate_override_reason = "gate_override_owner_unconfigured"
            else:
                timeline = self._client.list_issue_timeline(slug, pr_number)
                if has_exact_head_owner_gate_override(timeline, labels=labels, head_sha=head_sha, owner_logins=eff_owners, override_label=self._gate_override_label, pr_author=pr_author, repo=slug):
                    if not owner_changes_requested:
                        owner_approved = True
                else:
                    invalid_gate_override_reason = "gate_override_invalid_or_stale"
        elif (eff_auth and any(policy_parity.cm_decisions.decision_comment_is_trusted(c, authorities=eff_auth) and policy_parity.cm_decisions.DECISION_MARKER_RE.search(str(c.get("body") or "")) for c in comments if isinstance(c, Mapping))) or any(str(((c.get("user") or {}).get("login")) or "").strip().lower() in {a for raw in (*self._trusted_audit_creators, getattr(self._client, "status_creator_login", None) or "", *eff_owners) if (a := str(raw).strip().lower()) and a not in policy_parity._FORBIDDEN_GRAD_AUTHORS} and policy_parity.p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX in str(c.get("body") or "") for c in comments if isinstance(c, Mapping)) or (repo_policy is not None and repo_policy.p2_round_limit is not None and any(str(((c.get("user") or {}).get("login")) or "").strip().lower() == "github-actions[bot]" and "CODE_MOWER_AUDIT_PUBLICATION:" in str(c.get("body") or "") and '"verdict":"BLOCKED"' in str(c.get("body") or "") for c in comments if isinstance(c, Mapping))):
            timeline = self._client.list_issue_timeline(slug, pr_number)
        latest_base_change_at = policy_parity.latest_base_change_timestamp(timeline)
        p2_round_diffs, p2_round_ci_passed = policy_parity.collect_p2_history_evidence(self._client, slug, repo_id=repo_id, pr_number=pr_number, head_sha=head_sha, default_branch=default_branch, base_branch=base_branch, repo_private=repo_private, labels=labels, comments=comments, publication_runs=publication_runs, repo_policy=repo_policy, parse_binding=_parse_publication_comment_binding, is_internal_check=_is_internal_code_mower_check, housekeeping_re=_INTERNAL_HOUSEKEEPING_CHECK_RE, passing_conclusions=PASSING_CHECK_CONCLUSIONS, norm_builder=_normalize_audit_lane, norm_product=_normalize_audit_product_lane, recognized_builders=RECOGNIZED_BUILDER_LANES, verify_hk=_verify_hist_hk, base_touched_paths=base_touched, diff_provider=self._p2_diff_provider, latest_base_change_at=latest_base_change_at)

        raw_additions = pr_payload.get("additions")
        raw_deletions = pr_payload.get("deletions")
        raw_changed_count = pr_payload.get("changed_files")
        return PullRequestSnapshot(
            repo=slug,
            repo_id=repo_id,
            pr_number=pr_number,
            head_sha=head_sha,
            state=str(pr_payload.get("state") or "open").lower(),
            draft=bool(pr_payload.get("draft", False)),
            author=str((pr_payload.get("user") or {}).get("login") or ""),
            labels=labels,
            head_ref=str(head_obj.get("ref") or ""),
            base_ref=str(base_obj.get("ref") or ""),
            updated_at=str(pr_payload.get("updated_at") or ""),
            default_branch=default_branch,
            changed_files=changed_files,
            changed_files_incomplete=changed_files_incomplete,
            check_runs=check_runs,
            commit_statuses=commit_statuses,
            comments=comments,
            publication_runs=publication_runs,
            actions_read_enabled=self._client.actions_read_enabled,
            owner_approved=owner_approved,
            invalid_gate_override_reason=invalid_gate_override_reason,
            verified_check_workflows=verified_check_workflows,
            verified_housekeeping_passing_workflows=verified_housekeeping_passing_workflows,
            verified_non_housekeeping_workflows=verified_non_housekeeping_workflows,
            repo_private=repo_private,
            additions=raw_additions if type(raw_additions) is int and raw_additions >= 0 else None,
            deletions=raw_deletions if type(raw_deletions) is int and raw_deletions >= 0 else None,
            changed_files_count=raw_changed_count if type(raw_changed_count) is int and raw_changed_count >= 0 else None,
            repo_policy=repo_policy, decision_authorities=eff_auth, decision_authorities_override=self._decision_authorities_override, owner_logins=eff_owners, owner_changes_requested=owner_changes_requested,
            base_sha=base_sha, latest_base_change_at=latest_base_change_at, app_bot_login=getattr(self._client, "status_creator_login", None) or "", p2_round_diffs=p2_round_diffs, p2_round_ci_passed=p2_round_ci_passed,
        )

    def _fetch_cached_workflow_run(self, slug: str, rid: int, pub_runs: Mapping[int, Mapping[str, Any]]) -> Mapping[str, Any] | None:
        if (wf := pub_runs.get(rid)) is not None:
            return wf
        with self._workflow_meta_lock:
            if (ent := self._workflow_meta_cache.get((slug, rid))) is not None and (ent[1] is None or self._clock() < ent[1]):
                return ent[0]
        if (wf := policy_parity._safe_api(self._client.get_workflow_run, slug, rid)) is not None:
            with self._workflow_meta_lock:
                self._workflow_meta_cache[(slug, rid)] = (wf, None)
                self._workflow_meta_cache.move_to_end((slug, rid))
                if len(self._workflow_meta_cache) > _MAX_WORKFLOW_META_CACHE_ENTRIES:
                    self._workflow_meta_cache.popitem(last=False)
        return wf
    def _effective_publish_context(self, slug: str, publish_context: str | None, repo_policy: policy_parity.RepoPolicy | None) -> str | None:
        return (self._shadow_status_context if (self._shadow_status_context and ((rc := getattr(self._client, "_repo_status_contexts", None)) is None or rc.get(slug) == self._shadow_status_context)) else None) if (publish_context == GATE_STATUS_CONTEXT and repo_policy is not None and repo_policy.policy_error is None and repo_policy.gate_publisher_explicit and repo_policy.gate_publisher != "cloud_app") else publish_context
    def _resolve_repo_policy_and_config(
        self, slug: str, default_branch: str, *, repo_private: bool | None = None
    ) -> tuple[policy_parity.RepoPolicy | None, Mapping[str, Any] | None]:
        explicit_cfg = self._repo_configs.get(slug)
        if slug in self._repo_policies or not getattr(self._client, "allow_single_file_config_read", False):
            pol = self._repo_policies.get(slug)
            return (pol, None) if (pol is not None and pol.policy_error is not None) else (pol, explicit_cfg)
        if not default_branch:
            return policy_parity.RepoPolicy(policy_error="repo_policy_invalid"), None
        try:
            text = self._client.get_default_branch_config_text(slug, default_branch, repo_private=repo_private)
            pol = policy_parity.parse_repo_policy_text(text)
            return (pol, None) if pol.policy_error is not None else (pol, explicit_cfg if explicit_cfg is not None else policy_parity.cm_config.load_config_text(text))
        except PermissionProfileError:
            return policy_parity.RepoPolicy(policy_error="repo_policy_private_config_required" if repo_private is not False else "repo_policy_invalid"), None
        except GitHubAPIError as exc:
            if exc.status in {403, 404}:
                return policy_parity.RepoPolicy(policy_error="repo_policy_read_forbidden" if exc.status == 403 else "repo_policy_not_found"), None
            raise
        except (ValueError, UnicodeError, policy_parity.cm_config.ConfigError):
            return policy_parity.RepoPolicy(policy_error="repo_policy_invalid"), None

    def _resolve_repo_policy(self, slug: str, default_branch: str, *, repo_private: bool | None = None) -> policy_parity.RepoPolicy | None:
        return self._resolve_repo_policy_and_config(slug, default_branch, repo_private=repo_private)[0]

    def _persist_pr_ops_checkpoint_locked(self) -> None:
        self._checkpoint.pr_ops_last_heads = dict(self._pr_ops_last_heads)
        self._checkpoint.pr_ops_last_bases = dict(self._pr_ops_last_bases)
        self._checkpoint.pr_ops_base_floors = dict(self._pr_ops_base_floors)
        self._checkpoint.pr_ops_floored_deliveries = dict(self._floor_recorded_deliveries)
        self._checkpoint.save()

    @staticmethod
    def _pr_base_ref(pr_payload: Mapping[str, Any]) -> str:
        return str((pr_payload.get("base") or {}).get("ref") or "").strip()

    def _record_observed_base_drift(self, pr_key: str, old_base: str, new_base: str) -> bool:
        ob, nb = str(old_base or "").strip(), str(new_base or "").strip()
        if not (ob and nb and ob != nb):
            return False
        with self._checkpoint_lock:
            self._merge_pr_ops_transition_locked(pr_key, event_action="edited", previous_head_sha=None, previous_base_ref=ob, base_ref_changed=True, label_name=None)
        return True

    def _record_base_change_floor(
        self, slug: str, pr_number: int, snapshot: PullRequestSnapshot, events: Sequence[Mapping[str, Any]] | None, *, delivery_ids: Sequence[str] = ()
    ) -> None:
        # GitHub base_ref_changed timeline events omit target base_ref and can lag across rapid edits,
        # so always fail closed at max(now, prior PR floor, timeline, existing audits/comments).
        pr_key = f"{slug}#{pr_number}"
        tl_bc, now_iso = policy_parity.latest_base_change_timestamp(events or ()), _utc_iso(self._clock())
        with self._checkpoint_lock:
            prev_fl = self._pr_ops_base_floors.get(pr_key, "")
            if tl_bc == "__unknown__" or prev_fl == "__unknown__":
                fl_val = "__unknown__"
            else:
                cands = (
                    now_iso, prev_fl, tl_bc,
                    *(str(s.get("created_at") or s.get("updated_at") or "") for s in snapshot.commit_statuses if str(s.get("context") or "").strip().startswith(AUDIT_STATUS_PREFIX)),
                    *(str(r.get("started_at") or "") for r in snapshot.check_runs if str(r.get("name") or "").strip().startswith(AUDIT_STATUS_PREFIX)),
                    *(str(c.get("created_at") or "") for c in snapshot.comments),
                )
                fl_val = max(((ts[1], raw) for raw in cands if raw and raw != "__unknown__" and (ts := policy_parity.p2_cap._parse_timestamp(raw))[0] == 1), default=(0.0, now_iso))[1]
            self._pr_ops_base_floors[pr_key] = fl_val
            self._pr_ops_base_floors.move_to_end(pr_key)
            if snapshot.base_ref:
                self._pr_ops_last_bases[pr_key] = snapshot.base_ref
                self._pr_ops_last_bases.move_to_end(pr_key)
            for did in delivery_ids:
                if did:
                    self._floor_recorded_deliveries[did] = pr_key
                    self._floor_recorded_deliveries.move_to_end(did)
            for cache in (self._pr_ops_base_floors, self._pr_ops_last_bases, self._floor_recorded_deliveries):
                while len(cache) > self._max_checkpoint_pr_entries:
                    cache.popitem(last=False)
            self._persist_pr_ops_checkpoint_locked()

    def _merge_pr_ops_transition_locked(
        self, pr_key: str, *, event_action: str | None, previous_head_sha: str | None, previous_base_ref: str | None, base_ref_changed: bool, label_name: str | None, floor_recorded: bool = False, delivery_ids: Sequence[str] = (), event_updated_at: str | None = None
    ) -> None:
        if not (event_action or previous_head_sha or previous_base_ref or base_ref_changed or label_name):
            return
        cur = self._pending_pr_ops_transitions.get(pr_key, {})
        m_head, m_base, m_bc = previous_head_sha or cur.get("previous_head_sha"), previous_base_ref or cur.get("previous_base_ref"), bool(base_ref_changed or cur.get("base_ref_changed"))
        new_bc, cur_bc = bool(base_ref_changed or previous_base_ref), bool(cur.get("base_ref_changed") or cur.get("previous_base_ref"))
        m_fr = False if ((new_bc and not floor_recorded) or (cur_bc and not cur.get("floor_recorded"))) else bool(floor_recorded or cur.get("floor_recorded"))
        acts = {cur.get("event_action"), event_action}
        if "synchronize" in acts:
            m_act, m_lbl = "synchronize", None
        elif m_bc or m_base:
            m_act, m_lbl = "edited", None
        elif event_action in {"opened", "reopened", "closed"} or cur.get("event_action") in {"opened", "reopened", "closed"}:
            m_act, m_lbl = (event_action if event_action in {"opened", "reopened", "closed"} else cur.get("event_action")), None
        elif cur.get("event_action") and event_action and (cur.get("event_action") != event_action or cur.get("label_name") != label_name):
            m_act, m_lbl = "poll", None
        else:
            m_act, m_lbl = (event_action or cur.get("event_action")), (label_name if event_action in {"labeled", "unlabeled"} else cur.get("label_name"))
        new_dids = tuple(d for d in delivery_ids if d) if new_bc else ()
        m_dids = tuple(dict.fromkeys((*cur.get("delivery_ids", ()), *new_dids)))[-16:]
        new_u = event_updated_at if (new_bc and isinstance(event_updated_at, str) and policy_parity.p2_cap._parse_timestamp(event_updated_at)[0] == 1) else None
        cur_u = cur.get("event_updated_at") if cur_bc else None
        if new_bc and cur_bc:
            m_u = (new_u if policy_parity.p2_cap._parse_timestamp(new_u)[1] >= policy_parity.p2_cap._parse_timestamp(cur_u)[1] else cur_u) if (new_u and cur_u) else None
        else:
            m_u = new_u if new_bc else cur_u
        self._pending_pr_ops_transitions[pr_key] = {"event_action": m_act, "previous_head_sha": m_head, "previous_base_ref": m_base, "base_ref_changed": m_bc, "label_name": m_lbl, "floor_recorded": m_fr, "delivery_ids": m_dids, "event_updated_at": m_u}
        self._pending_pr_ops_transitions.move_to_end(pr_key)
        self._pr_ops_transition_seq[pr_key] = self._pr_ops_transition_seq.get(pr_key, 0) + 1
        self._pr_ops_transition_seq.move_to_end(pr_key)
        for cache in (self._pending_pr_ops_transitions, self._pr_ops_transition_seq):
            while len(cache) > self._max_checkpoint_pr_entries:
                cache.popitem(last=False)

    def _extract_verified_commit_messages(self, slug: str, pr_number: int, pr_payload: Mapping[str, Any], head_sha: str, repo_cfg: Mapping[str, Any]) -> tuple[str, ...]:
        if not pr_ops_lib.lineage_identity(repo_cfg).enabled:
            return ()
        declared, commits = pr_payload.get("commits"), self._client.list_pull_commits(slug, pr_number)
        base_sha = str((pr_payload.get("base") or {}).get("sha") or "").strip().lower()
        shas = [str(c.get("sha") or "").strip().lower() for c in commits if isinstance(c, Mapping) and isinstance(c.get("sha"), str) and isinstance(c.get("commit"), Mapping) and isinstance(c["commit"].get("message"), str)]
        if not (type(declared) is int and 0 <= declared <= 250 and len(commits) == declared and len(shas) == declared and all(policy_parity._FULL_SHA_RE.fullmatch(s) for s in shas) and len(set(shas)) == declared and ((declared == 0 and bool(policy_parity._FULL_SHA_RE.fullmatch(head_sha)) and head_sha == base_sha) or (declared > 0 and shas[-1] == head_sha))):
            raise GitHubAPIError("GET", f"/repos/{slug}/pulls/{pr_number}/commits", 502, "incomplete or drifted pull commit history")
        return tuple(c["commit"]["message"] for c in commits)

    def _filter_stale_audits_after_base_change(
        self, slug: str, pr_number: int, snapshot: PullRequestSnapshot, *, events: Sequence[Mapping[str, Any]] | None = None, base_changed: bool = False, force_drop: bool = False
    ) -> PullRequestSnapshot:
        pr_key = f"{slug}#{pr_number}"
        with self._checkpoint_lock:
            floor_at = self._pr_ops_base_floors.get(pr_key, "")
            if floor_at:
                self._pr_ops_base_floors.move_to_end(pr_key)
        has_trusted = bool(self._client.actions_read_enabled or self._trusted_audit_app_slugs or self._trusted_audit_creators) and bool(extract_exact_head_audit_verdicts(snapshot, trusted_audit_app_slugs=self._trusted_audit_app_slugs, trusted_audit_creators=self._trusted_audit_creators))
        if not base_changed and not floor_at and not has_trusted and not force_drop:
            return snapshot
        bc_at = "__unknown__" if force_drop else policy_parity.latest_base_change_timestamp(self._client.list_issue_timeline(slug, pr_number) if events is None else events)
        if floor_at == "__unknown__":
            bc_at = "__unknown__"
        elif bc_at != "__unknown__" and floor_at and (not bc_at or policy_parity._after_base_change({"created_at": floor_at}, bc_at)):
            bc_at = floor_at
        drop_all = force_drop or bc_at == "__unknown__" or (base_changed and not bc_at)
        if not drop_all and not bc_at:
            return snapshot
        keep_st = tuple(s for s in snapshot.commit_statuses if not str(s.get("context") or "").strip().startswith(AUDIT_STATUS_PREFIX) or (not drop_all and policy_parity._after_base_change({"created_at": str(s.get("created_at") or s.get("updated_at") or "")}, bc_at)))
        keep_cr = tuple(r for r in snapshot.check_runs if not str(r.get("name") or "").strip().startswith(AUDIT_STATUS_PREFIX) or str(r.get("status") or "").strip().lower() in NON_TERMINAL_CHECK_STATUSES or (not drop_all and policy_parity._after_base_change({"created_at": str(r.get("started_at") or "")}, bc_at)))
        def _comment_after_bc(c: Mapping[str, Any]) -> bool:
            if not policy_parity._after_base_change(c, bc_at):
                return False
            body = str(c.get("body") or "")
            if audit_publication.MARKER in body or audit_publication.DELTA_ENVELOPE_MARKER_RE.search(body):
                parsed = _parse_publication_comment_binding(c, repo_id=snapshot.repo_id, pr_number=snapshot.pr_number, head_sha=None)
                if parsed is None:
                    return False
                m = parsed[0]
                if not policy_parity._after_base_change({"created_at": policy_parity.utc_iso_from_epoch(m.get("created_at"))}, bc_at) or not policy_parity._env_created_at_ok(m, body, bc_at):
                    return False
            return True
        return replace(snapshot, latest_base_change_at=bc_at or "__unknown__", commit_statuses=keep_st, check_runs=keep_cr, comments=() if drop_all else tuple(c for c in snapshot.comments if _comment_after_bc(c)))

    def _apply_verified_lineage(
        self, slug: str, pr_number: int, *, snapshot: PullRequestSnapshot, full_comments: Sequence[Mapping[str, Any]], repo_cfg: Mapping[str, Any], commit_messages: Sequence[str], publish_context: str | None
    ) -> tuple[PullRequestSnapshot, GateVerdict | None]:
        identity = pr_ops_lib.lineage_identity(repo_cfg)
        _, lineage = pr_ops_lib.lineage_decision(pr_ops_lineage.Target(slug, pr_number, snapshot.head_ref, snapshot.head_sha), identity, pr_ops_lineage.Authorities(tuple(snapshot.decision_authorities)), pr_ops_lineage.History(list(full_comments)), author=snapshot.author, labels=snapshot.labels, commit_messages=tuple(commit_messages) if identity.enabled else ())
        if lineage.status != "ready":
            return snapshot, GateVerdict(repo=slug, pr_number=pr_number, head_sha=snapshot.head_sha, state="failure" if lineage.status == "conflict" else "pending", context=publish_context or GATE_STATUS_CONTEXT, description=f"Blocked: builder lineage {lineage.status} on {snapshot.head_sha[:7]} ({lineage.reason})"[:140], reasons=(f"pr_ops_lineage_{lineage.status or 'blocked'}",))
        present = {_normalize_audit_lane(lbl.split(":", 1)[1].strip()) for lbl in snapshot.labels if lbl.lower().startswith("builder:")}
        seen_exact = {lbl.strip() for lbl in snapshot.labels}
        extra = [f"builder:{_normalize_audit_lane(c) if _normalize_audit_lane(c) in RECOGNIZED_BUILDER_LANES else c}" for c in lineage.contributors if _normalize_audit_lane(c) not in present]
        lanes = pr_ops_mod.extract_lane_specs(repo_cfg)
        eligible_lanes = 0
        for lane in lanes:
            if not lane.manual and pr_ops_lineage.admit(lineage, lane.author_lane) and not any(vendor_families.same_vendor_family(c, lane.author_lane) for c in lineage.contributors):
                eligible_lanes += 1
                raw_needs = lane.needs.strip().lower()
                req_lbl = raw_needs if (raw_needs.startswith("needs-") and raw_needs.endswith(("-audit", "-review"))) else f"needs-{lane.author_lane.strip().lower()}-audit"
                if req_lbl not in seen_exact:
                    seen_exact.add(req_lbl); extra.append(req_lbl)  # noqa: E702
        if eligible_lanes == 0:
            return snapshot, GateVerdict(repo=slug, pr_number=pr_number, head_sha=snapshot.head_sha, state="pending", context=publish_context or GATE_STATUS_CONTEXT, description=f"Blocked: no eligible configured audit lane for {snapshot.head_sha[:7]}."[:140], reasons=("independent_review_required", "no_eligible_configured_audit_lane"))
        return (replace(snapshot, labels=(*snapshot.labels, *extra)) if extra else snapshot), None

    def _p2_owner_checkin_payload(
        self, slug: str, pr_number: int, *, snapshot: PullRequestSnapshot, repo_cfg: Mapping[str, Any], events: Sequence[Mapping[str, Any]] | None
    ) -> tuple[str | None, str, tuple[str, ...], Sequence[Mapping[str, Any]] | None]:
        if snapshot.repo_policy is None or snapshot.repo_policy.p2_round_limit is None or snapshot.changed_files is None or snapshot.changed_files_incomplete:
            return None, "", (), events
        eff_prot = tuple(dict.fromkeys((*DEFAULT_PROTECTED_PATH_PREFIXES, *snapshot.repo_policy.protected_paths)))
        nfiles = [e for r in snapshot.changed_files if (e := _normalize_changed_file_entry(r)) is not None]
        prot_hits = sorted({p for e in nfiles for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if _matches_protected_path(p, eff_prot)})
        if not prot_hits or "p2_round_limit_protected_path_owner_checkin" not in self._evaluator(snapshot).reasons:
            return None, "", (), events
        exact = extract_exact_head_audit_verdicts(snapshot, trusted_audit_authors=DEFAULT_TRUSTED_AUDIT_AUTHORS, trusted_audit_app_slugs=self._trusted_audit_app_slugs, trusted_audit_creators=self._trusted_audit_creators)
        _, _, p2_entries, _ = policy_parity.collect_publication_signals(snapshot, trusted_audit_authors=DEFAULT_TRUSTED_AUDIT_AUTHORS, exact_head_verdicts=exact, collect_p2_history=True, parse_binding=_parse_publication_comment_binding, is_attested=_is_publication_comment_attested, norm_lane=_normalize_audit_product_lane, allow_solo_owner_self=_has_recognized_agent_builder_provenance(snapshot.labels), repo_owner=slug.split("/", 1)[0].lower() if "/" in slug else "")
        req_info = policy_parity.required_p2_lanes(set(snapshot.labels), blocked_head_lanes=[ln for ln, st in exact.items() if st == "blocked"], norm_builder=_normalize_audit_lane, norm_product=_normalize_audit_product_lane, recognized_builders=RECOGNIZED_BUILDER_LANES)
        p2_eval = policy_parity.evaluate_p2_history(p2_entries, current_head_sha=snapshot.head_sha, repo_policy=snapshot.repo_policy, required_lanes=req_info[0], current_ci_passed=True, round_diffs=snapshot.p2_round_diffs, round_ci_passed=snapshot.p2_round_ci_passed) if req_info else None
        if p2_eval is None:
            return None, "", (), events
        events = self._client.list_issue_timeline(slug, pr_number) if events is None else events
        bad_bc, _bc_ts, bc_count = p2_bridge._base_change_info(events)
        if bad_bc:
            return None, "", (), events
        oc = repo_cfg.get("owner_surface") if isinstance(repo_cfg.get("owner_surface"), Mapping) else {}
        no_lbl, od_lbl, ov_lbl = (str(oc.get("needs_owner_label") or "").strip() or "needs-owner"), (str(oc.get("owner_decision_label") or "").strip() or "owner-decision"), (str(oc.get("gate_override_label") or "").strip() or "gate:override")
        scope_tag = f"bc={bc_count} scope={p2_bridge._checkin_scope_token(head_sha=snapshot.head_sha, base_ref=snapshot.base_ref, protected_paths=prot_hits, base_change_count=bc_count)}"
        body = p2_bridge.format_p2_owner_checkin_comment(repo_slug=slug, pr_number=pr_number, head_sha=snapshot.head_sha, evaluation=p2_eval, protected_paths=prot_hits, owner_decision_label=od_lbl, needs_owner_label=no_lbl, gate_override_label=ov_lbl).rstrip() + f"\n{p2_bridge.P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX} head_sha={snapshot.head_sha} {scope_tag} -->\n"
        checkin_labels = tuple(dict.fromkeys(lbl for lbl in (od_lbl, no_lbl) if lbl and lbl.lower() != ov_lbl.lower() and is_managed_pr_ops_label(lbl)))
        return body, scope_tag, checkin_labels, events

    def _reconcile_pr_ops(
        self, slug: str, pr_number: int, *, pr_payload: Mapping[str, Any], repo_cfg: Mapping[str, Any] | None,
        snapshot: PullRequestSnapshot | None = None, event_action: str | None = None,
        previous_head_sha: str | None = None, previous_base_ref: str | None = None,
        base_ref_changed: bool = False, label_name: str | None = None, publish_context: str | None = None,
        floor_recorded: bool = False, out_floor_recorded: list[bool] | None = None, delivery_ids: Sequence[str] = (), event_updated_at: str | None = None,
    ) -> tuple[PrOpsPlan | None, PullRequestSnapshot | None, GateVerdict | None, tuple[str, ...]]:
        if not self._client.profile.allows_pr_ops or self.repo_publish_mode(slug) != "active" or not isinstance(repo_cfg, Mapping):
            return None, snapshot, None, (snapshot.labels if snapshot is not None else ())
        head_obj = pr_payload.get("head") if isinstance(pr_payload.get("head"), Mapping) else {}
        base_obj = pr_payload.get("base") if isinstance(pr_payload.get("base"), Mapping) else {}
        head_repo_obj = head_obj.get("repo") if isinstance(head_obj.get("repo"), Mapping) else None
        base_repo_obj = base_obj.get("repo") if isinstance(base_obj.get("repo"), Mapping) else None
        head_repo_name = str(head_repo_obj.get("full_name") or "").strip().lower() if head_repo_obj is not None else ""
        base_repo_name = str(base_repo_obj.get("full_name") or "").strip().lower() if base_repo_obj is not None else ""
        is_fork = ("repo" in head_obj and head_repo_obj is None) or bool(head_repo_name and base_repo_name and head_repo_name != base_repo_name) or bool(head_repo_obj and base_repo_obj and head_repo_obj.get("id") is not None and base_repo_obj.get("id") is not None and head_repo_obj.get("id") != base_repo_obj.get("id"))
        pr_state, head_sha = str(pr_payload.get("state") or "open").strip().lower(), (snapshot.head_sha if snapshot is not None else str(head_obj.get("sha") or "")).strip().lower()
        head_ref, base_ref = (snapshot.head_ref, snapshot.base_ref) if snapshot is not None else (str(head_obj.get("ref") or "").strip(), str(base_obj.get("ref") or "").strip())
        pr_author = snapshot.author if snapshot is not None else str((pr_payload.get("user") or {}).get("login") or "")
        current_labels = snapshot.labels if snapshot is not None else tuple(str(it.get("name") or "") for it in (pr_payload.get("labels") or []) if isinstance(it, Mapping) and it.get("name"))
        action = event_action if event_action in SUPPORTED_PR_OPS_ACTIONS else ("closed" if pr_state == "closed" else "poll")
        common: dict[str, Any] = dict(profile=self._client.profile, client=GitHubAppPrOpsClient(self._client), allowlist=self._client.allowlist, repo_modes=self._repo_modes, repo=slug, pr_number=pr_number, event_action=action, head_sha=head_sha, head_ref=head_ref, base_ref=base_ref, pr_author=pr_author, current_labels=current_labels, cfg=repo_cfg, base_repo=base_repo_name)
        if pr_state == "closed":
            return reconcile_cloud_gate_pr_ops(**common, pr_state="closed"), snapshot, None, current_labels
        if snapshot is None or pr_state != "open":
            return None, snapshot, None, current_labels
        pr_key, prev_sha, prev_base = f"{slug}#{pr_number}", str(previous_head_sha or "").strip().lower(), str(previous_base_ref or "").strip()
        with self._checkpoint_lock:
            ckpt_prev, ckpt_base = str(self._pr_ops_last_heads.get(pr_key) or "").strip().lower(), str(self._pr_ops_last_bases.get(pr_key) or "").strip()
            ckpt_floor = self._pr_ops_base_floors.get(pr_key, "")
        if not policy_parity._FULL_SHA_RE.fullmatch(prev_sha) or prev_sha == head_sha:
            prev_sha = ckpt_prev if (policy_parity._FULL_SHA_RE.fullmatch(ckpt_prev) and ckpt_prev != head_sha) else ""
        if not prev_base or prev_base == base_ref:
            prev_base = ckpt_base if (ckpt_base and ckpt_base != base_ref) else ""
        events: Sequence[Mapping[str, Any]] | None = None
        if (
            bool(base_ref_changed)
            and not floor_recorded
            and bool(ckpt_base and ckpt_base == base_ref)
            and bool(ckpt_floor and ckpt_floor != "__unknown__")
            and isinstance(event_updated_at, str)
            and (ts_ev := policy_parity.p2_cap._parse_timestamp(event_updated_at))[0] == 1
            and (ts_fl := policy_parity.p2_cap._parse_timestamp(ckpt_floor))[0] == 1
            and ts_ev[1] <= ts_fl[1]
        ):
            events = self._client.list_issue_timeline(slug, pr_number)
            tl_bc = policy_parity.latest_base_change_timestamp(events)
            if tl_bc != "__unknown__" and (not tl_bc or not policy_parity._after_base_change({"created_at": tl_bc}, ckpt_floor)):
                floor_recorded = True
                prev_base = ""
        new_base_change = (bool(base_ref_changed) and not floor_recorded) or bool(prev_base and prev_base != base_ref)
        eff_base_changed = bool(base_ref_changed) or bool(prev_base and prev_base != base_ref)
        commit_messages = self._extract_verified_commit_messages(slug, pr_number, pr_payload, head_sha, repo_cfg)
        stale_trigger = (action == "synchronize") or bool(prev_sha and prev_sha != head_sha) or eff_base_changed
        oc = repo_cfg.get("owner_surface") if isinstance(repo_cfg.get("owner_surface"), Mapping) else {}
        hold_lows = {(str(oc.get("needs_owner_label") or "").strip() or "needs-owner").lower(), (str(oc.get("owner_decision_label") or "").strip() or "owner-decision").lower()}
        if events is None and stale_trigger and any(lbl.lower() in hold_lows for lbl in current_labels):
            events = self._client.list_issue_timeline(slug, pr_number)
        if new_base_change:
            events = self._client.list_issue_timeline(slug, pr_number) if events is None else events
            self._record_base_change_floor(slug, pr_number, snapshot, events, delivery_ids=delivery_ids)
            if out_floor_recorded is not None:
                out_floor_recorded[0] = True
        effective_snapshot = self._filter_stale_audits_after_base_change(slug, pr_number, snapshot, events=events, base_changed=eff_base_changed)
        fresh_verdicts = ({ln: val.upper() for ln, val in extract_exact_head_audit_verdicts(effective_snapshot, trusted_audit_app_slugs=self._trusted_audit_app_slugs, trusted_audit_creators=self._trusted_audit_creators).items() if val in {"pass", "blocked"}} if not new_base_change else {}) if (self._client.actions_read_enabled or self._trusted_audit_app_slugs or self._trusted_audit_creators) else None
        p2_body, p2_scope, p2_labels = None, "", ()
        if not new_base_change:
            pre_snap, pre_verdict = self._apply_verified_lineage(slug, pr_number, snapshot=effective_snapshot, full_comments=snapshot.comments, repo_cfg=repo_cfg, commit_messages=commit_messages, publish_context=publish_context)
            if pre_verdict is None:
                p2_body, p2_scope, p2_labels, events = self._p2_owner_checkin_payload(slug, pr_number, snapshot=pre_snap, repo_cfg=repo_cfg, events=events)
        plan_bc = new_base_change or (eff_base_changed and not fresh_verdicts)
        plan_common = {**common, "event_action": "poll"} if (eff_base_changed and not plan_bc and action == "edited") else common
        plan = reconcile_cloud_gate_pr_ops(**plan_common, pr_state="open", is_fork=is_fork, head_repo=head_repo_name, commit_messages=commit_messages, comments=snapshot.comments, events=events, decision_authorities=snapshot.decision_authorities, previous_head_sha=prev_sha, previous_base_ref="" if not plan_bc else prev_base, base_ref_changed=plan_bc, changed_label=str(label_name or "").strip(), fresh_verdicts=fresh_verdicts, p2_checkin_comment=p2_body, p2_checkin_scope=p2_scope, p2_checkin_labels=p2_labels)
        post_live_labels = effective_snapshot.labels
        if plan.applied:
            rm_low = {lbl.lower() for lbl in plan.labels_to_remove}
            updated = [lbl for lbl in effective_snapshot.labels if lbl.lower() not in rm_low]
            seen_low = {lbl.lower() for lbl in updated}
            updated.extend(lbl for lbl in (*plan.labels_to_add, *plan.p2_checkin_labels_to_add) if lbl.lower() not in seen_low and not seen_low.add(lbl.lower()))
            post_live_labels = tuple(updated)
            effective_snapshot = replace(effective_snapshot, labels=post_live_labels)
        effective_snapshot, lineage_verdict = self._apply_verified_lineage(slug, pr_number, snapshot=effective_snapshot, full_comments=snapshot.comments, repo_cfg=repo_cfg, commit_messages=commit_messages, publish_context=publish_context)
        return plan, effective_snapshot, lineage_verdict, post_live_labels

    def reconcile_pr(
        self,
        repo: str,
        pr_number: int,
        *,
        repo_id: int | None = None,
        expected_head_sha: str | None = None,
        source: str = "poll",
        delivery_id: str | None = None,
        event_action: str | None = None,
        previous_head_sha: str | None = None,
        previous_base_ref: str | None = None,
        base_ref_changed: bool = False,
        label_name: str | None = None,
        event_updated_at: str | None = None,
    ) -> PrReconcileResult:
        """Deterministically evaluate live PR state under per-head coordination lock."""

        slug = self._client.allowlist.assert_allowed(repo)
        repo_mode = self.repo_publish_mode(slug)
        publish_context = self._effective_publish_context(slug, self.publish_context_for_repo(slug), self._repo_policies.get(slug))
        last_policy: list[policy_parity.RepoPolicy | None] = [self._repo_policies.get(slug)]

        pr_key_t = f"{slug}#{pr_number}"
        try:
            self._client.token_provider.assert_not_halted()
            if self._client.profile.allows_pr_ops and repo_mode == "active":
                with self._checkpoint_lock:
                    already_recorded = bool(delivery_id) and (self._recorded_transition_deliveries.pop(delivery_id, False) is None)
                    if not already_recorded:
                        already_floored = bool(delivery_id) and self._floor_recorded_deliveries.get(delivery_id) == pr_key_t
                        self._merge_pr_ops_transition_locked(
                            pr_key_t,
                            event_action=event_action,
                            previous_head_sha=previous_head_sha,
                            previous_base_ref=None if already_floored else previous_base_ref,
                            base_ref_changed=base_ref_changed,
                            label_name=label_name,
                            floor_recorded=already_floored,
                            delivery_ids=(delivery_id,) if delivery_id else (),
                            event_updated_at=event_updated_at,
                        )
            initial_pr = self._client.get_pull_request(slug, pr_number)
        except (InstallationRevokedError, InstallationPermissionError, MutationsHaltedError) as exc:
            return PrReconcileResult(
                repo=slug,
                pr_number=pr_number,
                head_sha=expected_head_sha or "",
                source=source,
                profile=self._client.profile.name,
                status="halted",
                owner_action=exc.diagnostic,
            )

        if initial_pr is None:
            with self._checkpoint_lock:
                self._pending_pr_ops_transitions.pop(pr_key_t, None)
            return PrReconcileResult(
                repo=slug,
                pr_number=pr_number,
                head_sha=expected_head_sha or "",
                source=source,
                profile=self._client.profile.name,
                status="pr_closed",
            )

        live_state = str(initial_pr.get("state") or "").lower()
        live_head = str((initial_pr.get("head") or {}).get("sha") or "").lower()
        base_repo = (initial_pr.get("base") or {}).get("repo") or {}
        resolved_repo_id = (
            base_repo.get("id")
            if type(base_repo.get("id")) is int and base_repo.get("id") > 0
            else repo_id
        )
        stale_expected = bool(
            expected_head_sha and live_head and expected_head_sha.lower() != live_head
        )
        if live_state != "open":
            self._forget_open_pr(slug, pr_number)
            closed_pr_ops: PrOpsPlan | None = None
            if live_state == "closed" and self._client.profile.allows_pr_ops and repo_mode == "active":
                closed_pol, closed_cfg = self._resolve_repo_policy_and_config(slug, str(base_repo.get("default_branch") or ""), repo_private=base_repo.get("private") if type(base_repo.get("private")) is bool else None)
                if not (closed_pol is not None and closed_pol.gate_publisher_explicit and closed_pol.gate_publisher != "cloud_app"):
                    if closed_cfg is None:
                        return PrReconcileResult(repo=slug, pr_number=pr_number, head_sha=live_head, source=source, profile=self._client.profile.name, status="error", stale_expected_head=stale_expected, error="pr_ops_config_missing")
                    try:
                        closed_pr_ops, _, _, _ = self._reconcile_pr_ops(slug, pr_number, pr_payload=initial_pr, repo_cfg=closed_cfg, event_action=event_action)
                    except (InstallationRevokedError, InstallationPermissionError, MutationsHaltedError) as exc:
                        return PrReconcileResult(repo=slug, pr_number=pr_number, head_sha=live_head, source=source, profile=self._client.profile.name, status="halted", stale_expected_head=stale_expected, owner_action=exc.diagnostic)
                    except (RepositoryNotAllowedError, GitHubAppRateLimitError, RateLimitExceededError, PermissionProfileError):
                        raise
                    except (GitHubAPIError, GitHubAppAuthError, ValueError) as exc:
                        err_label = _transient_error_label(exc) if isinstance(exc, (GitHubAPIError, GitHubAppAuthError)) else "pr_ops_error"
                        return PrReconcileResult(repo=slug, pr_number=pr_number, head_sha=live_head, source=source, profile=self._client.profile.name, status="error", stale_expected_head=stale_expected, error=err_label)
                    if closed_pr_ops is not None and closed_pr_ops.status == "skipped" and "live PR state" in closed_pr_ops.reason:
                        return PrReconcileResult(repo=slug, pr_number=pr_number, head_sha=live_head, source=source, profile=self._client.profile.name, status="head_moving", stale_expected_head=stale_expected, error="pr_metadata_drifted", pr_ops_plan=closed_pr_ops)
            return PrReconcileResult(repo=slug, pr_number=pr_number, head_sha=live_head, source=source, profile=self._client.profile.name, status="pr_closed", stale_expected_head=stale_expected, pr_ops_plan=closed_pr_ops)

        self._remember_open_pr(slug, pr_number)
        locked_head = live_head
        locked_repo_id = resolved_repo_id
        last_drift_reason = "head_moving"
        last_observed_base = [self._pr_base_ref(initial_pr)]

        for _attempt in range(MAX_HEAD_RACE_RETRIES):
            coord_key: EvaluationKey = (
                str(locked_repo_id) if locked_repo_id is not None else slug,
                pr_number,
                locked_head,
            )
            current_locked_head = locked_head

            def _evaluate_fresh_once(
                expected_lock_head: str = current_locked_head,
                expected_repo_id: int | None = locked_repo_id,
                is_stale_expected: bool = stale_expected,
                publish_context: str | None = publish_context,
            ) -> PrReconcileResult | _HeadMoved:
                # Hold a SINGLE per-(repo, head_sha) coordination lock continuously across
                # live PR + peer evaluation AND bounded commit-status publication.
                with self._head_coordination_lock(slug, expected_lock_head):
                    fresh_pr = self._client.get_pull_request(slug, pr_number)
                    if fresh_pr is None or str(fresh_pr.get("state") or "").lower() != "open":
                        self._forget_open_pr(slug, pr_number)
                        return PrReconcileResult(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=expected_lock_head,
                            source=source,
                            profile=self._client.profile.name,
                            status="pr_closed",
                            stale_expected_head=is_stale_expected,
                        )
                    fresh_head = str((fresh_pr.get("head") or {}).get("sha") or "").lower()
                    if self._client.profile.allows_pr_ops and repo_mode == "active":
                        if fb := self._pr_base_ref(fresh_pr):
                            if last_observed_base[0]:
                                self._record_observed_base_drift(pr_key_t, last_observed_base[0], fb)
                            last_observed_base[0] = fb
                    fresh_repo = (fresh_pr.get("base") or {}).get("repo") or {}
                    fresh_repo_id = (
                        fresh_repo.get("id")
                        if type(fresh_repo.get("id")) is int and fresh_repo.get("id") > 0
                        else expected_repo_id
                    )
                    if fresh_head and fresh_head != expected_lock_head:
                        # Head advanced between initial fetch and lock acquisition; release
                        # this stale lock and re-coordinate under the actual snapshot HEAD.
                        return _HeadMoved(head_sha=fresh_head, repo_id=fresh_repo_id)

                    override_recheck_failed = False
                    resolved_repo_cfg_holder: list[Mapping[str, Any] | None] = [None]
                    try:
                        snapshot = self._build_snapshot(slug, fresh_pr, out_repo_config=resolved_repo_cfg_holder)
                        last_policy[0] = snapshot.repo_policy
                        publish_context = self._effective_publish_context(slug, publish_context, snapshot.repo_policy)
                        # Revalidate PR state and head.sha AFTER collecting checks, statuses,
                        # comments, and changed-file metadata so a push racing with
                        # /pulls/{n}/files cannot publish a verdict from mixed-HEAD metadata.
                        confirmed_pr = self._client.get_pull_request(slug, pr_number)
                        if (
                            snapshot.invalid_gate_override_reason is None
                            and self._gate_override_label
                            and snapshot.owner_logins
                            and any(lbl.strip().lower() == self._gate_override_label for lbl in snapshot.labels)
                        ):
                            override_recheck_failed = not has_exact_head_owner_gate_override(
                                self._client.list_issue_timeline(slug, pr_number),
                                labels=snapshot.labels,
                                head_sha=snapshot.head_sha,
                                owner_logins=snapshot.owner_logins,
                                override_label=self._gate_override_label,
                                pr_author=snapshot.author,
                                repo=snapshot.repo,
                            )
                    except _FATAL_AUTH_ERRORS:
                        raise
                    except (GitHubAPIError, GitHubAppAuthError) as exc:
                        # Fail closed: invalidate any stale code-mower/gate 'success' standing
                        # on expected_lock_head before returning status="error".
                        err_label = _transient_error_label(exc)
                        withheld = GateVerdict(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=expected_lock_head,
                            state="pending",
                            context=publish_context or GATE_STATUS_CONTEXT,
                            description=(
                                f"Withheld gate status for {expected_lock_head[:7]}: "
                                f"primary evaluation incomplete ({err_label})"
                            )[:140],
                            reasons=("primary_evaluation_incomplete",),
                        )
                        pub_err: StatusPublishResult | None = None
                        if (
                            publish_context is not None
                            and not self._client.token_provider.is_halted
                            and expected_lock_head
                        ):
                            try:
                                pub_err = self._client.publish_commit_status_idempotent(
                                    slug,
                                    expected_lock_head,
                                    state=withheld.state,
                                    description=withheld.description,
                                    context=withheld.context,
                                    target_url=withheld.target_url,
                                )
                            except _FATAL_AUTH_ERRORS:
                                raise
                            except (GitHubAPIError, GitHubAppAuthError):
                                pub_err = None
                        return PrReconcileResult(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=expected_lock_head,
                            source=source,
                            profile=self._client.profile.name,
                            status="error",
                            verdict=withheld,
                            publish_result=pub_err,
                            stale_expected_head=is_stale_expected,
                            error=err_label,
                        )
                    if (
                        confirmed_pr is None
                        or str(confirmed_pr.get("state") or "").lower() != "open"
                    ):
                        self._forget_open_pr(slug, pr_number)
                        return PrReconcileResult(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=expected_lock_head,
                            source=source,
                            profile=self._client.profile.name,
                            status="pr_closed",
                            stale_expected_head=is_stale_expected,
                        )
                    confirmed_head = str(
                        (confirmed_pr.get("head") or {}).get("sha") or ""
                    ).lower()
                    confirmed_repo = (confirmed_pr.get("base") or {}).get("repo") or {}
                    confirmed_repo_id = (
                        confirmed_repo.get("id")
                        if type(confirmed_repo.get("id")) is int and confirmed_repo.get("id") > 0
                        else fresh_repo_id
                    )
                    def _invalidate_before_drift_return(ops_plan: PrOpsPlan | None = None) -> PrReconcileResult | None:
                        if not (self._client.profile.allows_pr_ops and repo_mode == "active" and publish_context == GATE_STATUS_CONTEXT):
                            return None
                        if self._client.token_provider.is_halted or not snapshot.head_sha:
                            return None
                        try:
                            self._client.publish_commit_status_idempotent(
                                slug,
                                snapshot.head_sha,
                                state="pending",
                                description=f"Withheld gate status for {snapshot.head_sha[:7]}: PR drifted during gate publication."[:140],
                                context=publish_context or GATE_STATUS_CONTEXT,
                            )
                        except _FATAL_AUTH_ERRORS:
                            raise
                        except (GitHubAPIError, GitHubAppAuthError) as exc:
                            err_label = _transient_error_label(exc)
                            withheld_inv = GateVerdict(repo=slug, pr_number=pr_number, head_sha=snapshot.head_sha, state="pending", context=publish_context or GATE_STATUS_CONTEXT, description=f"Withheld gate status for {snapshot.head_sha[:7]}: drift invalidation failed ({err_label})"[:140], reasons=("primary_evaluation_incomplete",))
                            return PrReconcileResult(repo=slug, pr_number=pr_number, head_sha=snapshot.head_sha, source=source, profile=self._client.profile.name, status="error", verdict=withheld_inv, stale_expected_head=is_stale_expected, error=err_label, pr_ops_plan=ops_plan)
                        return None

                    if confirmed_head and confirmed_head != snapshot.head_sha:
                        return _HeadMoved(
                            head_sha=confirmed_head,
                            repo_id=confirmed_repo_id,
                            reason="head_moving",
                        )
                    if override_recheck_failed or _pr_metadata_fingerprint(confirmed_pr) != _pr_metadata_fingerprint(fresh_pr):
                        if self._client.profile.allows_pr_ops and repo_mode == "active":
                            if cb := self._pr_base_ref(confirmed_pr):
                                self._record_observed_base_drift(pr_key_t, self._pr_base_ref(fresh_pr), cb)
                                last_observed_base[0] = cb
                        if (inv_err := _invalidate_before_drift_return()) is not None:
                            return inv_err
                        return _HeadMoved(
                            head_sha=confirmed_head or snapshot.head_sha,
                            repo_id=confirmed_repo_id,
                            reason="pr_metadata_drifted",
                        )

                    pr_ops_plan, lineage_verdict, pr_ops_active_pass, expected_post_pr = None, None, False, fresh_pr
                    if self._client.profile.allows_pr_ops and repo_mode == "active" and publish_context == GATE_STATUS_CONTEXT:
                        if resolved_repo_cfg_holder[0] is None:
                            if snapshot.repo_policy is None or snapshot.repo_policy.policy_error is None:
                                lineage_verdict = GateVerdict(repo=slug, pr_number=pr_number, head_sha=snapshot.head_sha, state="pending", context=publish_context or GATE_STATUS_CONTEXT, description=f"Withheld gate status for {snapshot.head_sha[:7]}: PR ops config missing."[:140], reasons=("pr_ops_config_missing",))
                        else:
                            pr_ops_active_pass = True
                            with self._checkpoint_lock:
                                consumed_t = self._pending_pr_ops_transitions.pop(pr_key_t, None) or {"event_action": None, "previous_head_sha": None, "previous_base_ref": None, "base_ref_changed": False, "label_name": None, "floor_recorded": False, "delivery_ids": (), "event_updated_at": None}
                            floor_rec_flag = [bool(consumed_t.get("floor_recorded"))]
                            def _requeue_consumed_t() -> None:
                                req_t = dict(consumed_t)
                                if floor_rec_flag[0]:
                                    req_t["base_ref_changed"] = True
                                    req_t["previous_base_ref"] = None
                                    req_t["floor_recorded"] = True
                                with self._checkpoint_lock:
                                    self._merge_pr_ops_transition_locked(pr_key_t, **req_t)
                            try:
                                pr_ops_plan, updated_snap, lineage_verdict, post_live_labels = self._reconcile_pr_ops(slug, pr_number, pr_payload=fresh_pr, repo_cfg=resolved_repo_cfg_holder[0], snapshot=snapshot, publish_context=publish_context, out_floor_recorded=floor_rec_flag, **consumed_t)
                                post_pr = self._client.get_pull_request(slug, pr_number)
                            except (*_FATAL_AUTH_ERRORS, GitHubAppRateLimitError, RateLimitExceededError, PermissionProfileError):
                                _requeue_consumed_t()
                                raise
                            except (GitHubAPIError, GitHubAppAuthError, ValueError) as exc:
                                _requeue_consumed_t()
                                err_label = _transient_error_label(exc) if isinstance(exc, (GitHubAPIError, GitHubAppAuthError)) else "pr_ops_error"
                                withheld_ops = GateVerdict(repo=slug, pr_number=pr_number, head_sha=snapshot.head_sha, state="pending", context=publish_context or GATE_STATUS_CONTEXT, description=f"Withheld gate status for {snapshot.head_sha[:7]}: PR ops incomplete ({err_label})"[:140], reasons=("pr_ops_incomplete",))
                                pub_ops_err = policy_parity._safe_api(self._client.publish_commit_status_idempotent, slug, snapshot.head_sha, state=withheld_ops.state, description=withheld_ops.description, context=withheld_ops.context) if (not self._client.token_provider.is_halted and snapshot.head_sha) else None
                                return PrReconcileResult(repo=slug, pr_number=pr_number, head_sha=snapshot.head_sha, source=source, profile=self._client.profile.name, status="error", verdict=withheld_ops, publish_result=pub_ops_err, stale_expected_head=is_stale_expected, error=err_label)
                            if post_pr is not None and str(post_pr.get("state") or "").lower() == "open":
                                if pb := self._pr_base_ref(post_pr):
                                    self._record_observed_base_drift(pr_key_t, self._pr_base_ref(fresh_pr), pb)
                                    last_observed_base[0] = pb
                            if pr_ops_plan is not None and pr_ops_plan.status == "skipped" and "live PR state" in pr_ops_plan.reason:
                                _requeue_consumed_t()
                                if (inv_err := _invalidate_before_drift_return(pr_ops_plan)) is not None:
                                    return inv_err
                                return _HeadMoved(head_sha=confirmed_head or snapshot.head_sha, repo_id=confirmed_repo_id, reason="pr_metadata_drifted")
                            if post_pr is None or str(post_pr.get("state") or "").lower() != "open":
                                self._forget_open_pr(slug, pr_number)
                                return PrReconcileResult(repo=slug, pr_number=pr_number, head_sha=expected_lock_head, source=source, profile=self._client.profile.name, status="pr_closed", stale_expected_head=is_stale_expected)
                            expected_post_pr = {**fresh_pr, "labels": [{"name": lbl} for lbl in post_live_labels]} if (pr_ops_plan is not None and pr_ops_plan.applied) else fresh_pr
                            post_head = str((post_pr.get("head") or {}).get("sha") or "").lower()
                            if (post_head and post_head != snapshot.head_sha) or _pr_metadata_fingerprint(post_pr) != _pr_metadata_fingerprint(expected_post_pr):
                                _requeue_consumed_t()
                                if (inv_err := _invalidate_before_drift_return(pr_ops_plan)) is not None:
                                    return inv_err
                                return _HeadMoved(head_sha=post_head or snapshot.head_sha, repo_id=confirmed_repo_id, reason="head_moving" if (post_head and post_head != snapshot.head_sha) else "pr_metadata_drifted")
                            if pr_ops_plan is not None and pr_ops_plan.status == "ok":
                                pending_mid_ops = False
                                with self._checkpoint_lock:
                                    if pr_key_t in self._pending_pr_ops_transitions:
                                        pending_mid_ops = True
                                    else:
                                        self._pr_ops_last_heads[pr_key_t] = snapshot.head_sha; self._pr_ops_last_heads.move_to_end(pr_key_t)  # noqa: E702
                                        if snapshot.base_ref:
                                            self._pr_ops_last_bases[pr_key_t] = snapshot.base_ref; self._pr_ops_last_bases.move_to_end(pr_key_t)  # noqa: E702
                                        for cache in (self._pr_ops_last_heads, self._pr_ops_last_bases):
                                            while len(cache) > self._max_checkpoint_pr_entries:
                                                cache.popitem(last=False)
                                        self._persist_pr_ops_checkpoint_locked()
                                if pending_mid_ops:
                                    if (inv_err := _invalidate_before_drift_return(pr_ops_plan)) is not None:
                                        return inv_err
                                    return _HeadMoved(head_sha=snapshot.head_sha, repo_id=confirmed_repo_id, reason="pr_metadata_drifted")
                            if updated_snap is not None:
                                snapshot = updated_snap
                    elif self._client.profile.allows_pr_ops and repo_mode == "active":
                        with self._checkpoint_lock:
                            self._pending_pr_ops_transitions.pop(pr_key_t, None)

                    verdict = lineage_verdict if lineage_verdict is not None else self._evaluator(snapshot)
                    with self._checkpoint_lock:
                        self._set_pr_head_locked(slug, pr_number, snapshot.head_sha)
                        self._set_pr_verdict_locked(slug, pr_number, verdict)

                    peer_snapshots_checked: dict[int, tuple[Mapping[str, Any], int]] = {}
                    peer_verdicts, incomplete_peers = (
                        self._collect_live_shared_head_peer_verdicts(
                            slug,
                            pr_number,
                            snapshot.head_sha,
                            out_peer_snapshots=peer_snapshots_checked,
                            primary_base_ref=snapshot.base_ref if pr_ops_active_pass else "",
                        )
                    )
                    if incomplete_peers:
                        # Fail closed in BOTH shadow and active profiles: NEVER report or
                        # publish success from a partial subset of peers; in active mode,
                        # publish a bounded fail-closed 'error' status to invalidate any
                        # prior 'success' status standing on this shared head_sha.
                        details = ", ".join(incomplete_peers[:3])
                        withheld = GateVerdict(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=snapshot.head_sha,
                            state="error",
                            context=publish_context or GATE_STATUS_CONTEXT,
                            description=(
                                f"Withheld gate status for {snapshot.head_sha[:7]}: "
                                f"incomplete peer evaluation ({details})"
                            )[:140],
                            reasons=("shared_head_peer_incomplete",),
                        )
                        pub_err: StatusPublishResult | None = None
                        if (
                            publish_context is not None
                            and not self._client.token_provider.is_halted
                        ):
                            try:
                                pub_err = self._client.publish_commit_status_idempotent(
                                    slug,
                                    snapshot.head_sha,
                                    state=withheld.state,
                                    description=withheld.description,
                                    context=withheld.context,
                                    target_url=withheld.target_url,
                                )
                            except _FATAL_AUTH_ERRORS:
                                raise
                            except (GitHubAPIError, GitHubAppAuthError):
                                # If GitHub itself is unreachable, still return status="error".
                                pub_err = None
                        return PrReconcileResult(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=snapshot.head_sha,
                            source=source,
                            profile=self._client.profile.name,
                            status="error",
                            verdict=withheld,
                            publish_result=pub_err,
                            stale_expected_head=is_stale_expected,
                            error=f"incomplete shared-HEAD peer evaluation: {details}",
                            pr_ops_plan=pr_ops_plan,
                        )

                    effective_verdict = aggregate_shared_head_verdict(
                        [verdict, *peer_verdicts]
                    )
                    if publish_context is None:
                        with self._checkpoint_lock:
                            self._record_pr_freshness_locked(
                                slug,
                                pr_number,
                                snapshot.head_sha,
                                snapshot.updated_at,
                                f"shadow:{effective_verdict.state}",
                            )
                        return PrReconcileResult(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=snapshot.head_sha,
                            source=source,
                            profile=repo_mode,
                            status="shadow_observed",
                            verdict=effective_verdict,
                            stale_expected_head=is_stale_expected,
                        )

                    def _has_pending_transition(include_peers: bool) -> bool:
                        with self._checkpoint_lock:
                            if pr_key_t in self._pending_pr_ops_transitions:
                                return True
                            if include_peers:
                                for pnum, (_ppr, pseq) in peer_snapshots_checked.items():
                                    pk = f"{slug}#{pnum}"
                                    if self._pr_ops_transition_seq.get(pk, 0) != pseq:
                                        return True
                                    if (pt := self._pending_pr_ops_transitions.get(pk)) is not None and bool(pt.get("base_ref_changed") or pt.get("previous_base_ref")):
                                        return True
                            return False

                    pre_post_outcome: list[Any] = [None]

                    def _verify_live_before_success_post() -> bool:
                        pre_post_outcome[0] = None
                        if _has_pending_transition(True):
                            pre_post_outcome[0] = ("drift", snapshot.head_sha, "pr_metadata_drifted")
                            return False
                        try:
                            live_peer_nums, disc_bases, disc_drifted = self._discover_shared_head_peer_nums(
                                slug,
                                pr_number,
                                snapshot.head_sha,
                                primary_base_ref=snapshot.base_ref,
                            )
                            new_peer_found = False
                            for extra_num in sorted(live_peer_nums - set(peer_snapshots_checked)):
                                extra_pr = self._client.get_pull_request(slug, extra_num)
                                if extra_pr is None:
                                    new_peer_found = True
                                    continue
                                if str(extra_pr.get("state") or "").lower() != "open":
                                    self._forget_open_pr(slug, extra_num)
                                    continue
                                extra_head = str((extra_pr.get("head") or {}).get("sha") or "").lower()
                                if not extra_head or extra_head == snapshot.head_sha:
                                    new_peer_found = True
                                    if (db := disc_bases.get(extra_num, "")) and (eb := self._pr_base_ref(extra_pr)) and db != eb:
                                        self._record_observed_base_drift(f"{slug}#{extra_num}", db, eb)
                                    if extra_num in disc_drifted:
                                        with self._checkpoint_lock:
                                            self._merge_pr_ops_transition_locked(f"{slug}#{extra_num}", event_action="edited", previous_head_sha=None, previous_base_ref=None, base_ref_changed=True, label_name=None)
                            final_peers: dict[int, Mapping[str, Any] | None] = {}
                            for pnum, (ppr, _pseq) in peer_snapshots_checked.items():
                                pk = f"{slug}#{pnum}"
                                ppr_base = self._pr_base_ref(ppr)
                                if db := disc_bases.get(pnum, ""):
                                    self._record_observed_base_drift(pk, ppr_base, db)
                                if pnum in disc_drifted:
                                    with self._checkpoint_lock:
                                        self._merge_pr_ops_transition_locked(pk, event_action="edited", previous_head_sha=None, previous_base_ref=None, base_ref_changed=True, label_name=None)
                                fp = self._client.get_pull_request(slug, pnum)
                                final_peers[pnum] = fp
                                if fp is not None and str(fp.get("state") or "").lower() == "open":
                                    fp_base = self._pr_base_ref(fp)
                                    self._record_observed_base_drift(pk, ppr_base, fp_base)
                                    if db:
                                        self._record_observed_base_drift(pk, db, fp_base)
                            final_pr = self._client.get_pull_request(slug, pr_number)
                            if final_pr is not None and str(final_pr.get("state") or "").lower() == "open":
                                if fb := self._pr_base_ref(final_pr):
                                    self._record_observed_base_drift(pr_key_t, self._pr_base_ref(expected_post_pr), fb)
                                    last_observed_base[0] = fb
                        except _FATAL_AUTH_ERRORS:
                            raise
                        except (GitHubAPIError, GitHubAppAuthError) as exc:
                            pre_post_outcome[0] = ("error", exc)
                            return False
                        if final_pr is None or str(final_pr.get("state") or "").lower() != "open":
                            pre_post_outcome[0] = ("closed",)
                            return False
                        final_head = str((final_pr.get("head") or {}).get("sha") or "").lower()
                        if (final_head and final_head != snapshot.head_sha) or _pr_metadata_fingerprint(final_pr) != _pr_metadata_fingerprint(expected_post_pr):
                            pre_post_outcome[0] = ("drift", final_head or snapshot.head_sha, "head_moving" if (final_head and final_head != snapshot.head_sha) else "pr_metadata_drifted")
                            return False
                        if new_peer_found:
                            pre_post_outcome[0] = ("drift", snapshot.head_sha, "pr_metadata_drifted")
                            return False
                        for pnum, (ppr, _pseq) in peer_snapshots_checked.items():
                            fp = final_peers.get(pnum)
                            if fp is None or str(fp.get("state") or "").lower() != "open" or _pr_metadata_fingerprint(fp) != _pr_metadata_fingerprint(ppr):
                                pre_post_outcome[0] = ("drift", snapshot.head_sha, "pr_metadata_drifted")
                                return False
                        if _has_pending_transition(True):
                            pre_post_outcome[0] = ("drift", snapshot.head_sha, "pr_metadata_drifted")
                            return False
                        return True

                    if pr_ops_active_pass and _has_pending_transition(effective_verdict.state == "success"):
                        if (inv_err := _invalidate_before_drift_return(pr_ops_plan)) is not None:
                            return inv_err
                        return _HeadMoved(head_sha=snapshot.head_sha, repo_id=confirmed_repo_id, reason="pr_metadata_drifted")
                    effective_verdict = replace(effective_verdict, context=publish_context)
                    pub = self._client.publish_commit_status_idempotent(
                        slug,
                        snapshot.head_sha,
                        state=effective_verdict.state,
                        description=effective_verdict.description,
                        context=effective_verdict.context,
                        target_url=effective_verdict.target_url,
                        pre_post_check=_verify_live_before_success_post if (pr_ops_active_pass and effective_verdict.state == "success") else None,
                    )
                    if pr_ops_active_pass and effective_verdict.state == "success" and pub.action in {"published", "skipped_unchanged"}:
                        _verify_live_before_success_post()
                    if (outcome := pre_post_outcome[0]) is not None:
                        if outcome[0] in {"closed", "drift"} and (inv_err := _invalidate_before_drift_return(pr_ops_plan)) is not None:
                            return inv_err
                        if outcome[0] == "error":
                            err_label = _transient_error_label(outcome[1])
                            withheld_final = GateVerdict(repo=slug, pr_number=pr_number, head_sha=snapshot.head_sha, state="pending", context=publish_context or GATE_STATUS_CONTEXT, description=f"Withheld gate status for {snapshot.head_sha[:7]}: final PR recheck failed ({err_label})"[:140], reasons=("primary_evaluation_incomplete",))
                            pub_final_err = policy_parity._safe_api(self._client.publish_commit_status_idempotent, slug, snapshot.head_sha, state=withheld_final.state, description=withheld_final.description, context=withheld_final.context) if (not self._client.token_provider.is_halted and snapshot.head_sha) else None
                            return PrReconcileResult(repo=slug, pr_number=pr_number, head_sha=snapshot.head_sha, source=source, profile=self._client.profile.name, status="error", verdict=withheld_final, publish_result=pub_final_err, stale_expected_head=is_stale_expected, error=err_label, pr_ops_plan=pr_ops_plan)
                        if outcome[0] == "closed":
                            self._forget_open_pr(slug, pr_number)
                            return PrReconcileResult(repo=slug, pr_number=pr_number, head_sha=expected_lock_head, source=source, profile=self._client.profile.name, status="pr_closed", stale_expected_head=is_stale_expected)
                        return _HeadMoved(head_sha=outcome[1], repo_id=confirmed_repo_id, reason=outcome[2])
                    if pub.action == "aborted" or (pr_ops_active_pass and _has_pending_transition(effective_verdict.state == "success")):
                        if (inv_err := _invalidate_before_drift_return(pr_ops_plan)) is not None:
                            return inv_err
                        return _HeadMoved(head_sha=snapshot.head_sha, repo_id=confirmed_repo_id, reason="pr_metadata_drifted")
                    with self._checkpoint_lock:
                        self._record_pr_freshness_locked(
                            slug,
                            pr_number,
                            snapshot.head_sha,
                            snapshot.updated_at,
                            f"{publish_context}:{effective_verdict.state}",
                        )
                    return PrReconcileResult(
                        repo=slug,
                        pr_number=pr_number,
                        head_sha=snapshot.head_sha,
                        source=source,
                        profile=repo_mode,
                        status=pub.action,
                        verdict=effective_verdict,
                        publish_result=pub,
                        stale_expected_head=is_stale_expected,
                        pr_ops_plan=pr_ops_plan,
                    )

            try:
                raw_result, passes, coalesced = self._coordinator.run(
                    coord_key, _evaluate_fresh_once
                )
            except (
                InstallationRevokedError,
                InstallationPermissionError,
                MutationsHaltedError,
            ) as exc:
                return PrReconcileResult(
                    repo=slug,
                    pr_number=pr_number,
                    head_sha=locked_head,
                    source=source,
                    profile=self._client.profile.name,
                    status="halted",
                    stale_expected_head=stale_expected,
                    owner_action=exc.diagnostic,
                )

            if isinstance(raw_result, _HeadMoved):
                locked_head = raw_result.head_sha
                locked_repo_id = raw_result.repo_id
                last_drift_reason = raw_result.reason
                stale_expected = bool(
                    expected_head_sha and locked_head and expected_head_sha.lower() != locked_head
                )
                continue

            caller_stale_expected = bool(
                expected_head_sha
                and raw_result.head_sha
                and expected_head_sha.lower() != raw_result.head_sha.lower()
            )
            return PrReconcileResult(
                repo=raw_result.repo,
                pr_number=raw_result.pr_number,
                head_sha=raw_result.head_sha,
                source=source,
                profile=raw_result.profile,
                status=raw_result.status,
                verdict=raw_result.verdict,
                publish_result=raw_result.publish_result,
                stale_expected_head=caller_stale_expected,
                evaluation_passes=passes,
                coalesced=coalesced,
                owner_action=raw_result.owner_action,
                error=raw_result.error,
                pr_ops_plan=raw_result.pr_ops_plan,
            )

        publish_context = self._effective_publish_context(slug, publish_context, last_policy[0])
        drift_desc = (
            f"Withheld gate status for {locked_head[:7]}: PR metadata drifted during evaluation"
            if last_drift_reason == "pr_metadata_drifted"
            else f"Withheld gate status for {locked_head[:7]}: PR head moved during evaluation"
        )[:140]
        withheld_drift = GateVerdict(
            repo=slug,
            pr_number=pr_number,
            head_sha=locked_head,
            state="pending",
            context=publish_context or GATE_STATUS_CONTEXT,
            description=drift_desc,
            reasons=(last_drift_reason,),
        )
        pub_drift: StatusPublishResult | None = None
        if (
            publish_context is not None
            and not self._client.token_provider.is_halted
            and locked_head
        ):
            try:
                with self._head_coordination_lock(slug, locked_head):
                    pub_drift = self._client.publish_commit_status_idempotent(
                        slug,
                        locked_head,
                        state=withheld_drift.state,
                        description=withheld_drift.description,
                        context=withheld_drift.context,
                        target_url=withheld_drift.target_url,
                    )
            except _FATAL_AUTH_ERRORS as exc:
                return PrReconcileResult(
                    repo=slug,
                    pr_number=pr_number,
                    head_sha=locked_head,
                    source=source,
                    profile=self._client.profile.name,
                    status="halted",
                    stale_expected_head=stale_expected,
                    owner_action=exc.diagnostic,
                )
            except (GitHubAPIError, GitHubAppAuthError):
                pub_drift = None

        return PrReconcileResult(
            repo=slug,
            pr_number=pr_number,
            head_sha=locked_head,
            source=source,
            profile=self._client.profile.name,
            status="head_moving",
            verdict=withheld_drift,
            publish_result=pub_drift,
            stale_expected_head=stale_expected,
            error=last_drift_reason,
        )

    def _remember_open_pr(self, slug: str, pr_number: int) -> None:
        with self._checkpoint_lock:
            updated = sorted(
                set(self._checkpoint.open_prs_by_repo.get(slug, ())) | {pr_number}
            )
            self._checkpoint.open_prs_by_repo[slug] = updated

    def _forget_open_pr(self, slug: str, pr_number: int) -> None:
        pr_key = f"{slug}#{pr_number}"
        with self._checkpoint_lock:
            updated = sorted(
                set(self._checkpoint.open_prs_by_repo.get(slug, ())) - {pr_number}
            )
            self._checkpoint.open_prs_by_repo[slug] = updated
            self._checkpoint.pr_heads.pop(pr_key, None)
            self._checkpoint.last_verdicts.pop(pr_key, None)
            self._pending_pr_ops_transitions.pop(pr_key, None)
            self._pr_poll_freshness.pop(pr_key, None)

    def recommended_poll_interval_seconds(self, base_interval_seconds: int = 120) -> int:
        """Compute an adaptive poll interval bounded to stay inside installation rate limits."""

        base = max(10, int(base_interval_seconds))
        with self._checkpoint_lock:
            open_pr_count = sum(
                len(prs) for prs in self._checkpoint.open_prs_by_repo.values()
            )
        repo_count = max(1, len(self._client.allowlist.repositories))
        sweep_cost = max(1, repo_count + open_pr_count * ESTIMATED_REQUESTS_PER_PR)

        rate_limit = self._client.last_rate_limit
        hourly_limit = (
            rate_limit.limit
            if rate_limit is not None and rate_limit.limit is not None and rate_limit.limit > 0
            else DEFAULT_INSTALLATION_HOURLY_LIMIT
        )
        hourly_budget = max(1.0, hourly_limit * POLL_QUOTA_BUDGET_RATIO)
        steady_interval = int(math.ceil((3600.0 * sweep_cost) / hourly_budget))

        headroom_interval = base
        if rate_limit is not None and rate_limit.remaining is not None:
            now_ts = self._clock()
            seconds_to_reset = (
                max(60.0, rate_limit.reset_at - now_ts)
                if rate_limit.reset_at is not None
                else 3600.0
            )
            reserve = min(500, max(1, int(hourly_limit * POLL_WEBHOOK_RESERVE_RATIO)))
            usable_remaining = rate_limit.remaining - reserve
            if usable_remaining <= 0:
                headroom_interval = int(math.ceil(seconds_to_reset))
            else:
                headroom_interval = int(
                    math.ceil((seconds_to_reset * sweep_cost) / usable_remaining)
                )

        adaptive = max(steady_interval, headroom_interval)
        return max(base, min(MAX_ADAPTIVE_POLL_INTERVAL_SECONDS, adaptive))

    def _compute_sweep_pr_budget(self) -> int | None:
        """Return max PRs allowed to reconcile in this sweep based on live rate-limit headroom."""

        rate_limit = self._client.last_rate_limit
        if rate_limit is None or rate_limit.remaining is None:
            return None
        hourly_limit = (
            rate_limit.limit
            if rate_limit.limit is not None and rate_limit.limit > 0
            else DEFAULT_INSTALLATION_HOURLY_LIMIT
        )
        reserve = min(500, max(1, int(hourly_limit * POLL_WEBHOOK_RESERVE_RATIO)))
        usable = max(0, rate_limit.remaining - reserve)
        return usable // ESTIMATED_REQUESTS_PER_PR

    def _has_housekeeping_lookup_headroom(
        self, uncached_lookups: int, *, initial_remaining: int | None
    ) -> bool:
        """Reserve webhook + current-PR reconciliation quota before optional housekeeping lookups."""

        rate_limit = self._client.last_rate_limit
        if rate_limit is None or rate_limit.remaining is None:
            return True
        hourly_limit = (
            rate_limit.limit
            if rate_limit.limit is not None and rate_limit.limit > 0
            else DEFAULT_INSTALLATION_HOURLY_LIMIT
        )
        reserve = min(500, max(1, int(hourly_limit * POLL_WEBHOOK_RESERVE_RATIO)))
        effective_remaining = rate_limit.remaining
        if initial_remaining is not None:
            effective_remaining = min(effective_remaining, initial_remaining - uncached_lookups)
        with self._checkpoint_lock:
            allowlisted = self._client.allowlist.repositories
            inventoried_repos = sum(
                1 for r in allowlisted if r in self._checkpoint.open_prs_by_repo
            )
            inventoried_pr_count = sum(
                len(self._checkpoint.open_prs_by_repo[r])
                for r in allowlisted
                if r in self._checkpoint.open_prs_by_repo
            )
            uninventoried_repos = len(allowlisted) - inventoried_repos
        repo_count = max(1, len(allowlisted))
        est_prs_per_uninventoried = (
            max(1, math.ceil(inventoried_pr_count / inventoried_repos))
            if inventoried_repos > 0
            else 1
        )
        estimated_pr_count = max(
            1,
            inventoried_pr_count + uninventoried_repos * est_prs_per_uninventoried,
        )
        reconciliation_reserve = max(
            ESTIMATED_REQUESTS_PER_PR,
            repo_count + estimated_pr_count * ESTIMATED_REQUESTS_PER_PR,
        )
        return (effective_remaining - reserve) > reconciliation_reserve

    def poll_once(
        self,
        repos: Sequence[str] | None = None,
        *,
        force: bool = False,
    ) -> PollSweepReport:
        """Run one deterministic polling reconciliation sweep over allowlisted repositories."""

        if repos is None:
            target_repos = self._client.allowlist.repositories
        else:
            validated: list[str] = []
            for raw_repo in repos:
                slug = normalize_repo_slug(raw_repo)
                if not self._client.allowlist.contains(slug):
                    raise RepositoryNotAllowedError(
                        f"requested poll repository {slug!r} is outside the allowlist"
                    )
                if slug not in validated:
                    validated.append(slug)
            target_repos = tuple(validated)

        if not force and len(target_repos) > 1:
            with self._checkpoint_lock:
                offset = self._repo_poll_cursor % len(target_repos)
                self._repo_poll_cursor = (offset + 1) % len(target_repos)
            target_repos = target_repos[offset:] + target_repos[:offset]

        repo_results: list[RepoPollResult] = []
        observed_at = _utc_iso(self._clock())
        sweep_pr_budget: int | None = None
        reconciled_in_sweep = 0

        for slug in target_repos:
            if self._client.token_provider.is_halted:
                repo_results.append(
                    RepoPollResult(
                        repo=slug,
                        status="halted",
                        not_modified=False,
                        etag=None,
                        open_pr_count=0,
                        owner_action=self._client.token_provider.owner_action,
                    )
                )
                break

            try:
                pulls, not_modified, etag = self._fetch_authoritative_open_pulls(
                    slug,
                    force=force,
                )
            except (
                InstallationRevokedError,
                InstallationPermissionError,
                MutationsHaltedError,
            ) as exc:
                repo_results.append(
                    RepoPollResult(
                        repo=slug,
                        status="halted",
                        not_modified=False,
                        etag=None,
                        open_pr_count=0,
                        owner_action=exc.diagnostic,
                    )
                )
                break
            except RepositoryNotAllowedError:
                raise
            except (GitHubAPIError, GitHubAppAuthError) as exc:
                # Isolate transient repo-level API, rate-limit, or 5xx/network token-exchange
                # failures so remaining repositories still converge.
                repo_results.append(
                    RepoPollResult(
                        repo=slug,
                        status="error",
                        not_modified=False,
                        etag=None,
                        open_pr_count=0,
                        error=_transient_error_label(exc),
                    )
                )
                continue

            with self._checkpoint_lock:
                self._checkpoint.last_poll_at[slug] = _utc_iso(self._clock())
            target_prs: list[tuple[int, str, str, int | None]] = []
            for pr in pulls:
                pr_num = pr.get("number")
                if type(pr_num) is not int or pr_num <= 0:
                    continue
                pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
                pr_updated_at = str(pr.get("updated_at") or "")
                base_repo = (pr.get("base") or {}).get("repo") or {}
                raw_repo_id = base_repo.get("id")
                pr_repo_id = raw_repo_id if type(raw_repo_id) is int and raw_repo_id > 0 else None
                target_prs.append((pr_num, pr_head, pr_updated_at, pr_repo_id))

            now_sweep_ts = self._clock()
            if not force and len(target_prs) > 1:
                with self._checkpoint_lock:
                    freshness_snapshot = {
                        pr_num: self._pr_poll_freshness.get(f"{slug}#{pr_num}")
                        for pr_num, _h, _u, _r in target_prs
                    }

                def _poll_priority(
                    entry: tuple[int, str, str, int | None],
                    freshness_map: Mapping[int, tuple[str, str, str, float] | None] = freshness_snapshot,
                ) -> tuple[int, float, int]:
                    p_num, _p_head, _p_upd, _p_rid = entry
                    fresh = freshness_map.get(p_num)
                    if fresh is None:
                        return (0, 0.0, p_num)
                    _prev_head, _prev_upd, _prev_state, last_ts = fresh
                    # Every previously attempted due PR (changed, pending, error, or overdue
                    # success) competes strictly oldest-first so frequently updated PRs can
                    # never starve overdue reconciliations under tight budgets.
                    return (1, last_ts, p_num)

                target_prs.sort(key=_poll_priority)

            if not force and sweep_pr_budget is None:
                sweep_pr_budget = self._compute_sweep_pr_budget()
            pr_results: list[PrReconcileResult] = []
            halted_diag: OwnerActionDiagnostic | None = None

            for pr_num, pr_head, pr_updated_at, pr_repo_id in target_prs:
                if not force:
                    with self._checkpoint_lock:
                        fresh = self._pr_poll_freshness.get(f"{slug}#{pr_num}")
                    if fresh is not None and self._settled_pr_refresh_ttl_seconds > 0:
                        prev_head, prev_upd, prev_state, last_ts = fresh
                        unchanged = bool(
                            pr_head and prev_head == pr_head and prev_upd == pr_updated_at
                        )
                        age = now_sweep_ts - last_ts
                        expected_fresh_state = f"{self.publish_context_for_repo(slug) or 'shadow'}:success"
                        if (
                            unchanged
                            and prev_state == expected_fresh_state
                            and 0.0 <= age < self._settled_pr_refresh_ttl_seconds
                        ):
                            pr_results.append(
                                PrReconcileResult(
                                    repo=slug,
                                    pr_number=pr_num,
                                    head_sha=pr_head,
                                    source="poll",
                                    profile=self._client.profile.name,
                                    status="skipped_fresh",
                                )
                            )
                            continue

                    live_budget = self._compute_sweep_pr_budget()
                    budget_exhausted = (
                        sweep_pr_budget is not None and reconciled_in_sweep >= sweep_pr_budget
                    ) or (live_budget is not None and live_budget <= 0)
                    if budget_exhausted:
                        pr_results.append(
                            PrReconcileResult(
                                repo=slug,
                                pr_number=pr_num,
                                head_sha=pr_head,
                                source="poll",
                                profile=self._client.profile.name,
                                status="deferred_rate_limit",
                            )
                        )
                        continue

                reconciled_in_sweep += 1
                task = ReconciliationTask.create(
                    repo=slug,
                    repo_id=pr_repo_id,
                    pr_number=pr_num,
                    head_sha=pr_head or None,
                    source="poll",
                    now=self._clock(),
                )
                try:
                    receipt = self._dispatcher.dispatch(task)
                    if receipt.mode == "inline" and isinstance(receipt.result, list):
                        inline_items = [
                            item
                            for item in receipt.result
                            if isinstance(item, PrReconcileResult)
                        ]
                        if inline_items:
                            pr_res = inline_items[0]
                        else:
                            pr_res = PrReconcileResult(
                                repo=slug,
                                pr_number=pr_num,
                                head_sha=pr_head,
                                source="poll",
                                profile=self._client.profile.name,
                                status="error",
                                error="empty_inline_result",
                            )
                    elif receipt.mode == "inline" and isinstance(receipt.result, PrReconcileResult):
                        pr_res = receipt.result
                    elif not receipt.accepted:
                        pr_res = PrReconcileResult(
                            repo=slug,
                            pr_number=pr_num,
                            head_sha=pr_head,
                            source="poll",
                            profile=self._client.profile.name,
                            status="error",
                            error="dispatch_rejected",
                        )
                    else:
                        with self._checkpoint_lock:
                            self._record_pr_freshness_locked(
                                slug, pr_num, pr_head, pr_updated_at, "dispatched"
                            )
                        pr_res = PrReconcileResult(
                            repo=slug,
                            pr_number=pr_num,
                            head_sha=pr_head,
                            source="poll",
                            profile=self._client.profile.name,
                            status="dispatched",
                        )
                except (
                    InstallationRevokedError,
                    InstallationPermissionError,
                    MutationsHaltedError,
                ) as exc:
                    with self._checkpoint_lock:
                        cached_head = self._checkpoint.pr_heads.get(f"{slug}#{pr_num}", pr_head)
                    pr_res = PrReconcileResult(
                        repo=slug,
                        pr_number=pr_num,
                        head_sha=cached_head,
                        source="poll",
                        profile=self._client.profile.name,
                        status="halted",
                        owner_action=exc.diagnostic,
                    )
                except RepositoryNotAllowedError:
                    raise
                except TaskDispatchError:
                    with self._checkpoint_lock:
                        cached_head = self._checkpoint.pr_heads.get(f"{slug}#{pr_num}", pr_head)
                    pr_res = PrReconcileResult(
                        repo=slug,
                        pr_number=pr_num,
                        head_sha=cached_head,
                        source="poll",
                        profile=self._client.profile.name,
                        status="error",
                        error="dispatch_failed",
                    )
                except (GitHubAPIError, GitHubAppAuthError) as exc:
                    # Isolate single-PR transient API, rate-limit, or 5xx/network token-exchange
                    # errors so remaining PRs and repositories still converge.
                    with self._checkpoint_lock:
                        cached_head = self._checkpoint.pr_heads.get(f"{slug}#{pr_num}", pr_head)
                    pr_res = PrReconcileResult(
                        repo=slug,
                        pr_number=pr_num,
                        head_sha=cached_head,
                        source="poll",
                        profile=self._client.profile.name,
                        status="error",
                        error=_transient_error_label(exc),
                    )
                pr_results.append(pr_res)
                if pr_res.status in {"error", "head_moving"}:
                    with self._checkpoint_lock:
                        self._record_pr_freshness_locked(
                            slug,
                            pr_num,
                            pr_res.head_sha or pr_head,
                            pr_updated_at,
                            "error",
                        )
                if pr_res.status == "halted":
                    halted_diag = pr_res.owner_action
                    break

            with self._checkpoint_lock:
                active_open_count = len(self._checkpoint.open_prs_by_repo.get(slug, ()))
            if halted_diag is not None:
                repo_status = "halted"
            elif not_modified and not any(
                item.status in {"published", "dispatched", "error", "head_moving"}
                for item in pr_results
            ):
                repo_status = "not_modified"
            else:
                repo_status = "reconciled"
            repo_results.append(
                RepoPollResult(
                    repo=slug,
                    status=repo_status,
                    not_modified=not_modified,
                    etag=etag,
                    open_pr_count=active_open_count,
                    pr_results=tuple(pr_results),
                    owner_action=halted_diag,
                )
            )
            if halted_diag is not None:
                break

        with self._checkpoint_lock:
            self._checkpoint.etags = self._client.export_etags()
            self._checkpoint.save()

        halted = self._client.token_provider.is_halted
        return PollSweepReport(
            schema="code_mower.githubAppPollSweep.v1",
            profile=self._client.profile.name,
            observed_at=observed_at,
            halted=halted,
            repositories=tuple(repo_results),
            owner_action=self._client.token_provider.owner_action,
        )
