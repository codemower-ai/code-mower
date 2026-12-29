#!/usr/bin/env python3
"""Shared audit labeler primitives.

Phase 1 of the audit-adapter refactor extracts only the boring pieces that
were duplicated across the lane-specific labelers. Verdict parsing and workflow
entrypoints intentionally stay in the existing scripts until the staged rollout
has proven the shared library on main.
"""

from __future__ import annotations

import functools
import hashlib
import importlib.util
import inspect
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Pattern, Sequence
from urllib.parse import quote
import re
from itertools import chain as chain_arrivals

if __package__:
    try:
        from . import context_review as code_mower_context_review
        from . import builder_lineage as lineage_core
    except ImportError:  # pragma: no cover - copied tools fallback
        import context_review as code_mower_context_review  # type: ignore
        import builder_lineage as lineage_core  # type: ignore
else:  # pragma: no cover - direct helper execution
    import context_review as code_mower_context_review  # type: ignore
    import builder_lineage as lineage_core  # type: ignore


class _FallbackDecisions:  # pragma: no cover - fail-closed fallback without installed code_mower
    """Fail-closed decisions shim when code_mower is not installed in a consumer repo."""

    DecisionRecord = Any

    @staticmethod
    def decision_authorities_from_env(raw: str | None = None) -> tuple[str, ...]:
        text = raw if raw is not None else (os.environ.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE", "").strip() or os.environ.get("CODE_MOWER_DECISION_AUTHORITIES", ""))
        return tuple(item.strip() for item in text.split(",") if item.strip())

    @staticmethod
    def decision_authorities_from_config(config: Mapping[str, Any]) -> tuple[str, ...]:
        authorities: list[str] = []
        if isinstance(owner_surface := config.get("owner_surface"), Mapping) and (raw_owner := owner_surface.get("owner_login")) is not None:
            cands = [p.strip() for p in raw_owner.split(",")] if isinstance(raw_owner, str) else ([str(p).strip() for p in raw_owner] if isinstance(raw_owner, Sequence) and not isinstance(raw_owner, (bytes, bytearray)) else [str(raw_owner).strip()])
            authorities.extend(c for c in cands if c and c.lower() != "todo_owner_login")
        if isinstance(decisions_cfg := config.get("decisions"), Mapping):
            raw_auth = decisions_cfg.get("authorities")
            if isinstance(raw_auth, str):
                authorities.extend(item.strip() for item in raw_auth.split(",") if item.strip())
            elif isinstance(raw_auth, Sequence) and not isinstance(raw_auth, (bytes, bytearray)):
                authorities.extend(str(item).strip() for item in raw_auth if str(item).strip())
        return tuple(dict.fromkeys(authorities))

    @staticmethod
    def collect_decision_records_from_comments(comments: Sequence[Mapping[str, Any]] = (), *_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
        if any(isinstance(c, Mapping) and "CODE_MOWER_DECISION" in str(c.get("body") or "") for c in comments):
            print("warning: code_mower.decisions is unavailable; skipping CODE_MOWER_DECISION reconciliation (fail closed)", file=sys.stderr)
        return ()

    @staticmethod
    def audit_blockers_are_decision_covered(*_args: Any, **_kwargs: Any) -> bool:
        return False


def _load_code_mower_decisions() -> Any:
    def _compat(mod: Any) -> bool:
        fn = getattr(mod, "collect_decision_records_from_comments", None)
        try: return callable(fn) and "head_sha" in inspect.signature(fn).parameters  # noqa: E701
        except (TypeError, ValueError): return False  # noqa: E701
    try:
        from code_mower import decisions as mod
        if _compat(mod): return mod  # noqa: E701
    except ImportError:
        pass
    here = Path(__file__).resolve().parent
    src_mod = (here.parent / "code_mower/decisions.py") if here.name == "code_mower" else (here.parent / "src/code_mower/decisions.py")
    if not src_mod.parent.parent.is_symlink() and not src_mod.parent.is_symlink() and not src_mod.is_symlink() and src_mod.is_file():
        spec = importlib.util.spec_from_file_location("_code_mower_src_decisions", src_mod)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod
            try:
                spec.loader.exec_module(mod)
                if _compat(mod): return mod  # noqa: E701
            except Exception:
                pass
            sys.modules.pop(spec.name, None)
    return _FallbackDecisions


code_mower_decisions: Any = _load_code_mower_decisions()

try:
    if __package__:
        from . import vendor_families as code_mower_vendor_families
    else:  # pragma: no cover - direct helper execution
        import vendor_families as code_mower_vendor_families  # type: ignore
except ImportError:  # pragma: no cover - standalone tools/ fallback
    code_mower_vendor_families = None  # type: ignore


# GitHub documents a 65,536-character issue-comment body ceiling. Four-byte
# UTF-8 makes one legal body at most 256 KiB before its REST metadata. Keep a
# response comfortably above that single-record maximum, while the separate
# aggregate budgets prevent a large history or adaptive retries from growing
# without bound.
GITHUB_COMMENT_BODY_CHARACTERS = 65_536
GITHUB_COMMENT_RESPONSE_BYTES = 8 * 1024 * 1024
GITHUB_COMMENT_HISTORY_BYTES = 64 * 1024 * 1024
GITHUB_COMMENT_PAGE_SIZE = 100
GITHUB_COMMENT_HISTORY_ITEMS = 800
MAX_COMMENT_HISTORY_DRIFT_RETRIES = 3
MAX_COMMENT_HISTORY_DRIFT_RETRY_DELAY_SECONDS = 10.0


class GitHubResponseTooLarge(RuntimeError):
    """A bounded GitHub response crossed its explicit transport ceiling."""

    def __init__(self, response_bytes: int, maximum_bytes: int):
        super().__init__(f"GitHub response exceeds {maximum_bytes}-byte budget")
        self.response_bytes = response_bytes
        self.maximum_bytes = maximum_bytes


class CommentHistoryError(lineage_core.ContractError):
    """Authenticated GitHub comment history is incomplete or unstable."""


@dataclass(frozen=True)
class GitHubCommentPage:
    payload: object
    response_bytes: int


def decode_github_response(raw: str | bytes, *, maximum_bytes: int = GITHUB_COMMENT_RESPONSE_BYTES) -> Any:
    """Decode strict GitHub JSON under a GitHub-specific payload budget.

    This deliberately does not use the 256 KiB private-context decoder. A
    valid GitHub comment page can exceed that state-file ceiling.
    """
    if type(maximum_bytes) is not int or maximum_bytes <= 0:
        raise CommentHistoryError("Invalid GitHub response byte budget")
    if not isinstance(raw, (str, bytes)):
        raise CommentHistoryError("GitHub response must be JSON text")
    encoded = raw.encode("utf-8") if isinstance(raw, str) else raw
    if len(encoded) > maximum_bytes:
        raise GitHubResponseTooLarge(len(encoded), maximum_bytes)
    try:
        text = encoded.decode("utf-8")
    except UnicodeDecodeError:
        raise CommentHistoryError("GitHub response is not valid UTF-8 JSON") from None
    try:
        return lineage_core._json(text)
    except lineage_core.ContractError:
        raise CommentHistoryError("GitHub response is not valid unique-key JSON") from None


def _canonical_author_lane(lane: object) -> Any:
    if not isinstance(lane, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", lane.strip().lower()):
        return lane
    if code_mower_vendor_families is not None:
        return code_mower_vendor_families.canonicalize_lane_alias(lane)
    stripped = lane.strip().lower()
    mapped = lineage_core._CANONICAL_LANES.get(re.sub(r"_+", "-", stripped))
    return mapped if mapped is not None else stripped


def _same_vendor_family(left: object, right: object) -> bool:
    if code_mower_vendor_families is not None:
        return code_mower_vendor_families.same_vendor_family(left, right)
    if not (isinstance(left, str) and isinstance(right, str)):
        return False
    lt, rt = re.sub(r"[\s_]+", "-", left.strip().lower()), re.sub(r"[\s_]+", "-", right.strip().lower())
    lf, rf = lineage_core._vendor_family(lt), lineage_core._vendor_family(rt)
    return bool(lt and rt) and (lt == rt or (lf is not None and lf != "human" and lf == rf))


def lineage_identity(config):
    raw = config.get("builder_identity", {})
    if not isinstance(raw, dict):
        raise lineage_core.ContractError("Malformed builder identity configuration")
    if set(raw) - {"labels", "authors", "branch_prefixes", "trailers", "fix_round_mentions"}:
        raise lineage_core.ContractError("Unknown builder identity fields")
    aliases = {"grok-bot": "cursor", "claude_audit": "claude", "devin_cli": "devin"}

    def _legacy_lane(raw_lane: object) -> Any:
        if not isinstance(raw_lane, str):
            return raw_lane
        norm = raw_lane.strip().lower()
        return aliases.get(norm, norm)

    value = {"enabled": config.get("merge_authority_excludes_author", True)}
    for section in ("labels", "authors", "branch_prefixes"):
        mapping = raw.get(section, {})
        if not isinstance(mapping, dict):
            raise lineage_core.ContractError("Malformed identity mapping")
        value[section] = {key: _legacy_lane(lane) for key, lane in mapping.items()}
    trailers = raw.get("trailers", {})
    if not isinstance(trailers, dict):
        raise lineage_core.ContractError("Malformed identity mapping")
    parsed_trailers: dict[str, Any] = {}
    for raw_key, lane in trailers.items():
        if not isinstance(raw_key, str) or (match := lineage_core._BUILDER_TRAILER_RE.match(raw_key.strip())) is None or not match.group(1):
            raise lineage_core.ContractError("Malformed builder trailer mapping")
        token = re.sub(r"[\s_]+", "-", match.group(1).strip().lower())
        target_lane = _legacy_lane(lane)
        previous = parsed_trailers.get(token)
        if previous is not None and previous != target_lane:
            raise lineage_core.ContractError("Conflicting normalized trailers aliases")
        parsed_trailers[token] = target_lane
    if parsed_trailers:
        value["trailers"] = parsed_trailers
    value["require_verified_lineage"] = bool(value["branch_prefixes"])
    return lineage_core.Identity(value)


def lineage_authorities(config, *, extra=()):
    """Validate raw authority declarations before existing explicit selectors."""
    owner, decisions = config.get('owner_surface', {}), config.get('decisions', {})
    if not isinstance(owner, Mapping) or not isinstance(decisions, Mapping):
        raise lineage_core.ContractError('Malformed authority configuration')
    if 'owner_login' in owner and not isinstance(owner['owner_login'], str):
        raise lineage_core.ContractError('Malformed owner authority')
    selected = decisions.get('authorities', ())
    if isinstance(selected, str):
        selected = [item.strip() for item in selected.split(',') if item.strip()]
    lineage_core.Authorities(selected)
    lineage_core.Authorities(extra)
    return lineage_core.Authorities((*code_mower_decisions.decision_authorities_from_config(config), *extra))


def lineage_decision(target, identity, authorities, history, *, author, labels, private=(), commit_messages=(), commit_authors=None):
    """One complete target-bound consumer decision, including empty histories.

    The caller selects public-only evidence explicitly by leaving private empty;
    selected private-store read failures must propagate before entering here.
    """
    if not isinstance(target, lineage_core.Target):
        raise lineage_core.ContractError("Exact lineage target required")
    if not isinstance(identity, lineage_core.Identity):
        raise lineage_core.ContractError("Validated identity policy required")
    if not isinstance(authorities, lineage_core.Authorities):
        raise lineage_core.ContractError("Explicit lineage authorities required")
    if not isinstance(history, lineage_core.History):
        raise lineage_core.ContractError("Readable complete history required")
    bound = lineage_core.Chain.from_arrivals(target, chain_arrivals(
        lineage_core.parse_markers(history, authorities), private))
    return bound, lineage_core.resolve(bound, identity, author, labels, commit_messages=commit_messages, commit_authors=commit_authors)


def lineage_commit_messages(fetch_page, *, expected_count=None, expected_head_sha=None,
                            page_size=100, max_pages=3, max_items=lineage_core.MAX_COMMIT_MESSAGES):
    """Fetch bounded PR commit messages and fail closed on truncation or drift."""
    if expected_count is not None:
        if type(expected_count) is not int or expected_count < 0 or expected_count > max_items:
            raise lineage_core.ContractError("PR commit count invalid or exceeds bounded trailer limit")
        if expected_count == 0 and expected_head_sha is None:
            return ()
    if type(page_size) is not int or not 1 <= page_size <= 100 or type(max_pages) is not int or not 1 <= max_pages <= 3:
        raise lineage_core.ContractError("Invalid PR commits pagination budget")
    messages, seen_shas = [], set()
    for page in range(1, max_pages + 1):
        raw = fetch_page(page, page_size)
        if not isinstance(raw, list) or len(raw) > page_size:
            raise lineage_core.ContractError("GitHub PR commits page is unreadable")
        for item in raw:
            commit = item.get("commit") if isinstance(item, Mapping) else None
            if not isinstance(commit, Mapping) or not isinstance(commit.get("message"), str):
                raise lineage_core.ContractError("GitHub PR commit message is unreadable")
            sha = item.get("sha")
            if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha.strip()):
                raise lineage_core.ContractError("GitHub PR commit SHA is missing or invalid")
            sha_norm = sha.strip().lower()
            if sha_norm in seen_shas:
                raise lineage_core.ContractError("GitHub PR commits changed during pagination")
            seen_shas.add(sha_norm)
            messages.append(commit["message"])
            if len(messages) > max_items:
                raise lineage_core.ContractError("PR commit count exceeds bounded trailer inspection limit")
        if len(raw) < page_size:
            break
        if page == max_pages and (expected_count is None or len(messages) < expected_count):
            raise lineage_core.ContractError("PR commits pagination truncated")
    if expected_count is not None and len(messages) != expected_count:
        raise lineage_core.ContractError("Fetched PR commit count does not match PR metadata")
    if expected_head_sha is not None:
        if not isinstance(expected_head_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", expected_head_sha.strip()):
            raise lineage_core.ContractError("Expected PR head SHA is invalid")
        if expected_head_sha.strip().lower() not in seen_shas:
            raise lineage_core.ContractError("Fetched PR commits do not contain current PR head")
    return tuple(messages)


def fetch_pr_commit_messages(repo: str, pr_number: int, *, pr_payload: Mapping[str, Any] | None = None,
                             tokens: Sequence[GitHubToken]) -> tuple[str, ...]:
    """Fetch bounded PR commit messages via the authenticated GitHub REST API."""
    is_map = isinstance(pr_payload, Mapping)
    return lineage_commit_messages(
        lambda page, size: github_request_with_fallback(
            "GET", f"/repos/{repo}/pulls/{pr_number}/commits?per_page={size}&page={page}",
            tokens=tokens, maximum_bytes=GITHUB_COMMENT_RESPONSE_BYTES,
        ),
        expected_count=pr_payload["commits"] if is_map and "commits" in pr_payload else None,
        expected_head_sha=(str(((pr_payload.get("head") or {}).get("sha")) or "") or None) if is_map else None,
    )


def lineage_admission(decision, reviewer):
    if not lineage_core.admit(decision, reviewer):
        raise lineage_core.ContractError("Lineage admission refused: " + decision.reason)
    return decision


def lineage_snapshot(repo, number, payload):
    """Validate fetched REST metadata without converting missing fields to defaults."""
    if not isinstance(payload, Mapping) or payload.get("number") != number:
        raise lineage_core.ContractError("Exact fetched PR metadata required")
    try:
        target = lineage_core.Target(payload["base"]["repo"]["full_name"], number,
                                     payload["head"]["ref"], payload["head"]["sha"])
        if target.repo != repo.lower() or not isinstance(payload["labels"], list):
            raise ValueError
        labels = tuple(item["name"] for item in payload["labels"])
        author = payload["user"]["login"]
    except (KeyError, TypeError, ValueError):
        raise lineage_core.ContractError("Exact fetched PR target, author and labels required") from None
    return target, author, labels


def lineage_history(fetch_page, *, page_size=GITHUB_COMMENT_PAGE_SIZE, max_pages=8,
                    max_items=None, max_response_bytes=GITHUB_COMMENT_RESPONSE_BYTES,
                    max_total_bytes=GITHUB_COMMENT_HISTORY_BYTES, return_raw=False,
                    drift_retries=0, drift_retry_delay_seconds=0.0, sleep=None):
    """Fetch one complete, stable GitHub comment history within explicit bounds.

    Oversized multi-comment responses halve ``per_page`` and restart at page 1.
    Every successful attempt proves a short terminal page. The completed result
    is fetched a second time at the accepted page size so duplicate IDs,
    omissions, edits, insertions and deletions during pagination fail closed.
    When ``drift_retries >= 1``, transient pagination/reread drift retries from
    scratch with a fresh observed map up to ``drift_retries`` times.
    """
    if type(max_pages) is not int or not 1 <= max_pages <= 8:
        raise lineage_core.ContractError("Invalid lineage history page budget")
    if type(page_size) is not int or not 1 <= page_size <= 100:
        raise lineage_core.ContractError("Invalid lineage history page size")
    item_budget = page_size * max_pages if max_items is None else max_items
    if type(item_budget) is not int or item_budget < 1:
        raise lineage_core.ContractError("Invalid lineage history item budget")
    if (type(max_response_bytes) is not int or max_response_bytes < 1
            or type(max_total_bytes) is not int or max_total_bytes < max_response_bytes):
        raise lineage_core.ContractError("Invalid lineage history byte budget")
    if type(drift_retries) is not int or not 0 <= drift_retries <= MAX_COMMENT_HISTORY_DRIFT_RETRIES:
        raise lineage_core.ContractError("Invalid lineage history drift retry budget")
    if (type(drift_retry_delay_seconds) not in (int, float)
            or not math.isfinite(drift_retry_delay_seconds)
            or not 0 <= drift_retry_delay_seconds <= MAX_COMMENT_HISTORY_DRIFT_RETRY_DELAY_SECONDS):
        raise lineage_core.ContractError("Invalid lineage history drift retry delay")
    sleep_fn = time.sleep if sleep is None else sleep
    if not callable(sleep_fn):
        raise lineage_core.ContractError("Invalid lineage history sleep callable")
    # Eight data pages historically allowed 800 comments. This request budget
    # also covers terminal proofs, one stable reread, and several size restarts.
    request_budget = max_pages * 4 + 8
    requests = total_bytes = 0
    observed: dict[int, str] = {}
    pagination_drift = False

    class _DriftError(Exception):
        pass

    def encoded_size(value):
        try:
            return len(json.dumps(value, ensure_ascii=False, allow_nan=False,
                                  sort_keys=True, separators=(",", ":")).encode("utf-8"))
        except (TypeError, ValueError, RecursionError):
            raise CommentHistoryError("GitHub comment page is not serializable JSON") from None

    def request(page, size):
        nonlocal requests, total_bytes
        if requests >= request_budget:
            raise CommentHistoryError("GitHub comment history exceeds request-page budget")
        requests += 1
        try:
            result = fetch_page(page, size)
        except GitHubResponseTooLarge as exc:
            total_bytes += exc.response_bytes
            if total_bytes > max_total_bytes:
                raise CommentHistoryError("GitHub comment history exceeds total-byte budget") from None
            raise
        except CommentHistoryError:
            raise
        if isinstance(result, GitHubCommentPage):
            raw, response_bytes = result.payload, result.response_bytes
        else:
            raw, response_bytes = result, encoded_size(result)
        if type(response_bytes) is not int or response_bytes < 0:
            raise CommentHistoryError("GitHub comment page has no exact byte count")
        if response_bytes > max_response_bytes:
            total_bytes += response_bytes
            if total_bytes > max_total_bytes:
                raise CommentHistoryError("GitHub comment history exceeds total-byte budget")
            raise GitHubResponseTooLarge(response_bytes, max_response_bytes)
        total_bytes += response_bytes
        if total_bytes > max_total_bytes:
            raise CommentHistoryError("GitHub comment history exceeds total-byte budget")
        return raw

    def attempt(size):
        nonlocal pagination_drift
        items = []
        fingerprints: dict[int, str] = {}
        page = 1
        while True:
            raw = request(page, size)
            try:
                lineage_core.History(raw)
            except lineage_core.ContractError:
                raise CommentHistoryError("GitHub comment page is unreadable") from None
            if len(raw) > size:
                raise CommentHistoryError("GitHub comment page exceeds requested item count")
            for comment in raw:
                comment_id = comment.get("id")
                if type(comment_id) is not int or comment_id <= 0:
                    raise CommentHistoryError("GitHub comment has no stable positive id")
                fingerprint = json.dumps(comment, ensure_ascii=False, allow_nan=False,
                                         sort_keys=True, separators=(",", ":"))
                if comment_id in fingerprints:
                    raise CommentHistoryError("GitHub comment history contains duplicate ids")
                if comment_id in observed and observed[comment_id] != fingerprint:
                    pagination_drift = True
                else:
                    observed[comment_id] = fingerprint
                fingerprints[comment_id] = fingerprint
                items.append(comment)
                if len(items) > item_budget:
                    raise CommentHistoryError("GitHub comment history exceeds item budget")
            if len(raw) < size:
                if pagination_drift:
                    raise _DriftError("GitHub comment history changed during pagination")
                return items, fingerprints
            page += 1

    for retry_index in range(drift_retries + 1):
        # Reset per-attempt request/observed state while keeping total_bytes
        # cumulative across retries to enforce the overall byte ceiling.
        requests = 0
        observed.clear()
        pagination_drift = False
        accepted_size = page_size
        try:
            while True:
                try:
                    first, first_fingerprints = attempt(accepted_size)
                    break
                except GitHubResponseTooLarge:
                    if accepted_size == 1:
                        raise CommentHistoryError(
                            "One GitHub comment exceeds the per-response byte budget"
                        ) from None
                    accepted_size = max(1, accepted_size // 2)

            if set(observed) - set(first_fingerprints):
                raise _DriftError("GitHub comment history omitted ids after adaptive restart")
            try:
                second, second_fingerprints = attempt(accepted_size)
            except GitHubResponseTooLarge:
                raise CommentHistoryError("GitHub comment history changed during stable reread") from None
            if ([item["id"] for item in first] != [item["id"] for item in second]
                    or first_fingerprints != second_fingerprints):
                raise _DriftError("GitHub comment history changed during stable reread")
            return second if return_raw else lineage_core.History(second)
        except _DriftError as exc:
            if retry_index >= drift_retries:
                raise CommentHistoryError(str(exc)) from None
            if drift_retry_delay_seconds > 0:
                sleep_fn(drift_retry_delay_seconds)
    raise CommentHistoryError("GitHub comment history changed during stable reread")


def lineage_projection(decision):
    """Bounded public status only; unresolved ownership is never advertised."""
    if not isinstance(decision, lineage_core.Lineage) or decision.target is None:
        raise lineage_core.ContractError("Target-bound lineage decision required")
    return dict(status=decision.status, reason=decision.reason,
                contributors=list(decision.contributors),
                current_writer=decision.current_writer if decision.status == "ready" else None,
                head_sha=decision.target.head_sha, owner_action=decision.owner_action)


def lineage_from_environment(repo, number, payload, history, *, reviewer, accounts=(), commit_messages=()):
    """Trusted workflow projection, emitted from accepted policy by init/the gate.

    Only declared typed Identity fields are supported. Legacy trailers and prose
    confer no lineage authority; old layouts refuse until regenerated.
    """
    identity = lineage_core.Identity.from_text(os.environ[AUTHOR_EXCLUSION_ENV])
    identity = identity.with_reviewer_floor(reviewer, accounts)
    authorities = lineage_core.Authorities(code_mower_decisions.decision_authorities_from_env())
    target, author, labels = lineage_snapshot(repo, number, payload)
    _, decision = lineage_decision(target, identity, authorities, history,
                                  author=author, labels=labels, commit_messages=commit_messages)
    return decision

MIN_ABBREVIATED_SHA_LENGTH = 7
AUTHOR_EXCLUSION_ENV = "CODE_MOWER_AUTHOR_EXCLUSION_JSON"
ACTIONS_RUN_MARKER_RE = re.compile(
    r"<!--\s*CODE_MOWER_AUDIT_RUN:\s*run_id=([0-9]+)"
    r"(?:\s+comment_id=([0-9]+))?"
    r"(?:\s+body_sha256=([0-9a-f]{64}))?\s*-->"
)
TRUSTED_ACTIONS_AUDIT_EVENTS = frozenset({"pull_request_target"})
AUDIT_RUN_NON_TERMINAL_STATUSES = frozenset(
    {"queued", "requested", "waiting", "pending", "in_progress"}
)
HEAD_SHA_LINE_RE = re.compile(r"Head SHA:\s*`?([0-9a-fA-F]{7,40})`?", re.IGNORECASE)


@dataclass(frozen=True)
class LabelDecision:
    issue_number: int
    add_label: str
    remove_labels: tuple[str, ...]
    reviewed_sha: Optional[str] = None
    reason: str = ""


@dataclass(frozen=True)
class GitHubToken:
    name: str
    value: str


@dataclass(frozen=True)
class ActionsRunMarker:
    run_id: str
    comment_id: str
    body_sha256: str


@dataclass(frozen=True)
class AuditVerdict:
    verdict: str
    updated_at: str
    created_at: str
    comment_id: int
    comment_index: int
    run_id: str

    def sort_key(self) -> tuple[str, str, int, int]:
        return (self.updated_at, self.created_at, self.comment_id, self.comment_index)


@dataclass(frozen=True)
class AuditRunInFlight:
    run_id: str
    job_name: str
    queued_since: str
    run_status: str
    job_status: str
    job_conclusion: str

    def description(self) -> str:
        run_id = self.run_id or "unknown"
        job_name = self.job_name or "unknown"
        queued_since = self.queued_since or "unknown"
        return f"run {run_id} job {job_name!r} queued since {queued_since}"


@dataclass(frozen=True)
class LaneConfig:
    name: str
    display_name: str
    needs_label: str
    done_label: str
    blocked_label: str
    trailer_prefix: str
    default_authors: tuple[str, ...]
    authors_env_var: Optional[str]
    pass_patterns: tuple[Pattern[str], ...]
    blocked_patterns: tuple[Pattern[str], ...]
    label_state_fallbacks: bool = False
    decision_coverage: bool = False
    token_env_vars: tuple[str, ...] = ("GITHUB_TOKEN",)

    @functools.lru_cache(maxsize=1)
    def trailer_pattern(self) -> Pattern[str]:
        labels = "|".join(
            re.escape(label)
            for label in (self.done_label, self.blocked_label, self.needs_label)
        )
        return re.compile(
            rf"<!--\s*{re.escape(self.trailer_prefix)}:\s*({labels})\s*-->",
            flags=re.IGNORECASE,
        )

    def default_comment_authors(self) -> frozenset[str]:
        return _author_csv_set(",".join(self.default_authors))

    def configured_comment_authors(self) -> frozenset[str]:
        if not self.authors_env_var:
            return frozenset()
        return _author_csv_set(os.environ.get(self.authors_env_var) or "")

    def comment_authors(self) -> frozenset[str]:
        return self.default_comment_authors() | self.configured_comment_authors()

    def is_default_comment_author(self, login: str) -> bool:
        return login.strip().lower() in self.default_comment_authors()

    def is_configured_comment_author(self, login: str) -> bool:
        return login.strip().lower() in self.configured_comment_authors()

    def github_tokens_from_env(self) -> tuple[GitHubToken, ...]:
        tokens = []
        seen = set()
        for name in self.token_env_vars:
            value = (os.environ.get(name) or "").strip()
            if not value or value in seen:
                continue
            tokens.append(GitHubToken(name, value))
            seen.add(value)
        return tuple(tokens)


def _author_csv_set(raw_authors: str) -> frozenset[str]:
    return frozenset(
        author.strip().lower()
        for author in raw_authors.split(",")
        if author.strip()
    )


class GitHubRequestError(RuntimeError):
    def __init__(self, method: str, path: str, code: int, response_body: str) -> None:
        self.method = method
        self.path = path
        self.code = code
        self.response_body = response_body
        super().__init__(f"GitHub API {method} {path} failed: HTTP {code}\n{response_body}")


class IssueCommentPaginationLimitExceeded(RuntimeError):
    """Raised when issue comments exceed the configured safe pagination cap."""


def _string_mapping(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {
        str(key): str(item)
        for key, item in value.items()
        if str(key) and str(item)
    }


def load_author_exclusion_config(raw: str | None = None) -> Mapping[str, Any]:
    text = raw if raw is not None else os.environ.get(AUTHOR_EXCLUSION_ENV, "")
    if not text:
        return {"enabled": False}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {"enabled": False}
    return parsed if isinstance(parsed, Mapping) else {"enabled": False}


def builder_identity_matches(
    *,
    labels: Sequence[str],
    author: str,
    text: str,
    config: Mapping[str, Any],
) -> tuple[str, ...]:
    if not bool(config.get("enabled")):
        return ()
    label_map = _string_mapping(config.get("labels"))
    for src in ("builder:cursor", "builder:grok-bot"):
        if (v := label_map.get(src)) and _canonical_author_lane(v) == "cursor":
            label_map.setdefault("builder:grok-build", v)
            break
    author_map = {
        key.lower(): value
        for key, value in _string_mapping(config.get("authors")).items()
    }
    for src in ("cursor[bot]", "grok-bot[bot]"):
        if (v := author_map.get(src)) and _canonical_author_lane(v) == "cursor":
            author_map.setdefault("grok-build[bot]", v)
            break
    matches: list[str] = []

    for label in labels:
        lane = label_map.get(str(label))
        if lane:
            matches.append(lane)

    lane = author_map.get(author.lower())
    if lane:
        matches.append(lane)

    return tuple(dict.fromkeys(matches))


def author_exclusion_reason(
    *,
    lane_name: str,
    labels: Sequence[str],
    author: str,
    text: str,
    config: Mapping[str, Any] | None = None,
) -> str | None:
    exclusion_config = config or load_author_exclusion_config()
    matches = builder_identity_matches(
        labels=labels,
        author=author,
        text=text,
        config=exclusion_config,
    )
    if not matches:
        return None
    canonical_matches = tuple(dict.fromkeys(_canonical_author_lane(item) for item in matches))
    if len(canonical_matches) > 1:
        return "conflicting builder identity; skipping author-excluded label update"
    builder_lane = canonical_matches[0]
    if _same_vendor_family(builder_lane, lane_name):
        return f"{lane_name} lane excluded for builder-authored PR"
    return None


def load_json(path: Path) -> Dict[str, Any]:
    return lineage_core._json(path.read_text(encoding="utf-8"))


def extract_reviewed_sha(body: str) -> Optional[str]:
    patterns = [
        r"Head SHA:\*\*\s*`?([0-9a-fA-F]{7,40})`?",
        r"Head SHA:\s*`?([0-9a-fA-F]{7,40})`?",
    ]
    for pattern in patterns:
        match = re.search(pattern, body, flags=re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def sha_matches_reviewed_head(reviewed_sha: str, current_head_sha: str) -> bool:
    reviewed = reviewed_sha.lower()
    current = current_head_sha.lower()
    if len(reviewed) < MIN_ABBREVIATED_SHA_LENGTH or len(current) < MIN_ABBREVIATED_SHA_LENGTH:
        return False
    return reviewed == current or current.startswith(reviewed)


def sha_matches(a: str, b: str) -> bool:
    a, b = a.lower(), b.lower()
    if len(a) < MIN_ABBREVIATED_SHA_LENGTH or len(b) < MIN_ABBREVIATED_SHA_LENGTH:
        return False
    return a == b or b.startswith(a) or a.startswith(b)


def github_request(
    method: str,
    path: str,
    *,
    token: str,
    body: Optional[Dict[str, Any]] = None,
    allow_missing: bool = False,
    allow_empty: bool = False,
    maximum_bytes: int = GITHUB_COMMENT_RESPONSE_BYTES,
    include_response_bytes: bool = False,
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        f"https://api.github.com{path}",
        data=data,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            response_body = response.read(maximum_bytes + 1)
            if allow_empty and not response_body and not include_response_bytes:
                return None
            payload = decode_github_response(response_body, maximum_bytes=maximum_bytes)
            if include_response_bytes:
                return GitHubCommentPage(payload, len(response_body))
            return payload
    except urllib.error.HTTPError as exc:
        try:
            if allow_missing and exc.code == 404:
                return None
            response_body = exc.read().decode("utf-8", errors="replace")
            raise GitHubRequestError(method, path, exc.code, response_body) from exc
        finally:
            exc.close()


def github_request_with_fallback(
    method: str,
    path: str,
    *,
    tokens: Sequence[GitHubToken],
    body: Optional[Dict[str, Any]] = None,
    allow_missing: bool = False,
    allow_empty: bool = False,
    maximum_bytes: int = GITHUB_COMMENT_RESPONSE_BYTES,
    include_response_bytes: bool = False,
) -> Any:
    """Use the optional PAT first, then fall back to GITHUB_TOKEN on auth errors."""
    token_list = tuple(tokens)
    last_error: Optional[GitHubRequestError] = None
    for index, token in enumerate(token_list):
        try:
            return github_request(
                method,
                path,
                token=token.value,
                body=body,
                allow_missing=allow_missing,
                allow_empty=allow_empty,
                maximum_bytes=maximum_bytes,
                include_response_bytes=include_response_bytes,
            )
        except GitHubRequestError as exc:
            last_error = exc
            if exc.code not in {401, 403}:
                raise
            suffix = (
                "; trying next token"
                if index < len(token_list) - 1
                else "; no more tokens"
            )
            print(
                f"warning: {method} {path} failed with HTTP {exc.code} using "
                f"{token.name}{suffix}",
                file=sys.stderr,
            )
    if last_error is not None:
        raise last_error
    raise RuntimeError(f"no GitHub tokens available for {method} {path}")


def parse_csv_set(raw: str) -> frozenset[str]:
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def parse_audit_run_id(body: str) -> str:
    marker = parse_audit_run_marker(body)
    return marker.run_id if marker else ""


def parse_audit_run_marker(body: str) -> Optional[ActionsRunMarker]:
    match = ACTIONS_RUN_MARKER_RE.search(body)
    if not match:
        return None
    return ActionsRunMarker(
        run_id=match.group(1),
        comment_id=match.group(2) or "",
        body_sha256=match.group(3) or "",
    )


def audit_run_marker_body_digest_matches(body: str) -> bool:
    match = ACTIONS_RUN_MARKER_RE.search(body)
    if not match or not match.group(2) or not match.group(3):
        return False
    canonical_marker = (
        "<!-- CODE_MOWER_AUDIT_RUN: "
        f"run_id={match.group(1)} comment_id={match.group(2)} -->"
    )
    canonical_body = body[: match.start()] + canonical_marker + body[match.end() :]
    digest = hashlib.sha256(canonical_body.encode("utf-8")).hexdigest()
    return digest == match.group(3)


def workflow_path_matches(path: str, trusted_workflows: Sequence[str]) -> bool:
    if not path:
        return False
    return any(path == item or path.endswith("/" + item) for item in trusted_workflows)


def flatten_paginated_items(payload: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if isinstance(payload, list):
        for page in payload:
            if isinstance(page, list):
                items.extend(item for item in page if isinstance(item, dict))
            elif isinstance(page, dict):
                items.append(page)
    return items


def audit_comment_head_sha(body: str) -> str:
    match = HEAD_SHA_LINE_RE.search(body)
    return match.group(1) if match else ""


def terminal_audit_trailer_verdict(
    lane: Mapping[str, Any],
    body: str,
    *,
    decisions: Sequence[code_mower_decisions.DecisionRecord] = (),
) -> str:
    candidates: list[tuple[int, str]] = []
    for label_key, verdict in (("done", "done"), ("blocked", "blocked")):
        label = str(lane.get(label_key) or "")
        if not label:
            continue
        index = body.rfind(": " + label + " -->")
        if index >= 0:
            candidates.append((index, verdict))
    if not candidates:
        return ""
    verdict = max(candidates, key=lambda item: item[0])[1]
    if (
        verdict == "blocked"
        and lane.get("decision_coverage") is True
        and code_mower_decisions.audit_blockers_are_decision_covered(
            body,
            decisions,
            lane=str(lane.get("author_lane") or lane.get("id") or ""),
        )
    ):
        return "done"
    return verdict


def current_audit_trailer_verdict(
    lane: Mapping[str, Any],
    body: str,
    *,
    head_sha: str,
    decisions: Sequence[code_mower_decisions.DecisionRecord] = (),
) -> str:
    if "Head SHA: `" + head_sha + "`" not in body:
        return ""
    return terminal_audit_trailer_verdict(lane, body, decisions=decisions)


def latest_current_audit_verdict(
    lane: Mapping[str, Any],
    comments: Sequence[Mapping[str, Any]],
    *,
    head_sha: str,
    trusted_comment_author: Callable[
        [Mapping[str, Any], str, str, object, str | None],
        bool,
    ],
    decision_authorities: Sequence[str] = (),
    context_required: bool = False,
) -> str:
    verdict = latest_current_audit_verdict_detail(
        lane,
        comments,
        head_sha=head_sha,
        trusted_comment_author=trusted_comment_author,
        decision_authorities=decision_authorities,
        context_required=context_required,
    )
    return verdict.verdict if verdict else ""


def latest_current_audit_verdict_detail(
    lane: Mapping[str, Any],
    comments: Sequence[Mapping[str, Any]],
    *,
    head_sha: str,
    trusted_comment_author: Callable[
        [Mapping[str, Any], str, str, object, str | None],
        bool,
    ],
    decision_authorities: Sequence[str] = (),
    context_required: bool = False,
) -> AuditVerdict | None:
    try:
        context_input = code_mower_context_review.latest_input(comments, authorities=decision_authorities)
    except (ValueError, TypeError, RecursionError):
        # A broken latest control declaration cannot expose an older PASS.
        return None
    if context_required and (context_input is None or not context_input['required']):
        return None
    decisions = code_mower_decisions.collect_decision_records_from_comments(
        comments,
        authorities=decision_authorities,
    )
    candidates: list[tuple[AuditVerdict, str, str, object]] = []
    for index, comment in enumerate(comments):
        author = str(((comment.get("user") or {}).get("login")) or "")
        body = str(comment.get("body") or "")
        verdict = current_audit_trailer_verdict(
            lane,
            body,
            head_sha=head_sha,
            decisions=decisions,
        )
        failed_context_check = any(marker in body for marker in (
            "<!-- CODE_MOWER_AUDIT_REQUEUE: kind=unknown -->",
            "<!-- CODE_MOWER_AUDIT_REQUEUE: kind=stale -->",
        )) and audit_comment_head_sha(body) == head_sha
        if not verdict and not (context_input is not None and failed_context_check):
            continue
        if context_input is not None:
            matches = code_mower_context_review.review_matches(body, context_input, head=head_sha)
            # If the control-comment fetch itself failed, the wrapper cannot
            # name a revision. Its current-head UNKNOWN still invalidates PASS.
            # A verdict explicitly bound to a different revision never does.
            unbound_failure = failed_context_check and code_mower_context_review.REVIEW_MARKER not in body
            if not matches and not unbound_failure:
                continue
        if context_input is not None and failed_context_check:
            # A later failed authorization/input check must supersede an older
            # PASS even when both the code head and selected revision match.
            verdict = "unknown"
        if not verdict:
            continue
        try:
            comment_id = int(comment.get("id") or 0)
        except (TypeError, ValueError):
            comment_id = 0
        updated = str(
            comment.get("updated_at")
            or comment.get("updatedAt")
            or comment.get("created_at")
            or comment.get("createdAt")
            or ""
        )
        created = str(comment.get("created_at") or comment.get("createdAt") or "")
        candidates.append(
            (
                AuditVerdict(
                    verdict=verdict,
                    updated_at=updated,
                    created_at=created,
                    comment_id=comment_id,
                    comment_index=index,
                    run_id=parse_audit_run_id(body),
                ),
                author,
                body,
                comment.get("id"),
            )
        )
    for candidate, author, body, raw_comment_id in sorted(
        candidates, key=lambda item: item[0].sort_key(), reverse=True
    ):
        if trusted_comment_author(lane, author, body, raw_comment_id, None):
            return candidate
    return None


def audit_verdict_newer_than_in_flight(
    verdict: AuditVerdict | None,
    detail: AuditRunInFlight,
) -> bool:
    if (
        verdict is None
        or verdict.verdict != "done"
        or not verdict.updated_at
        or not detail.queued_since
    ):
        return False
    try:
        verdict_run_id = int(verdict.run_id)
        detail_run_id = int(detail.run_id)
    except (TypeError, ValueError):
        verdict_run_id = None
        detail_run_id = None
    if verdict_run_id is not None and detail_run_id is not None:
        if verdict_run_id != detail_run_id:
            return verdict_run_id > detail_run_id
    if verdict.updated_at > detail.queued_since:
        return True
    if verdict.updated_at != detail.queued_since:
        return False
    return False


def attested_non_current_audit_heads(
    lanes: Sequence[Mapping[str, Any]],
    comments: Sequence[Mapping[str, Any]],
    *,
    head_sha: str,
    trusted_comment_author: Callable[
        [Mapping[str, Any], str, str, object, str | None],
        bool,
    ],
) -> list[str]:
    heads: list[str] = []
    seen_heads: set[str] = set()
    comment_bodies = [str(comment.get("body") or "") for comment in comments]
    for comment, body in zip(comments, comment_bodies, strict=True):
        author = str(((comment.get("user") or {}).get("login")) or "")
        reviewed = audit_comment_head_sha(body)
        if not reviewed or reviewed in seen_heads or sha_matches(reviewed, head_sha):
            continue
        warning_marker = f"<!-- CODE_MOWER_HISTORY_REWRITE_WARNING previous={reviewed} current={head_sha} -->"
        if any(warning_marker in existing for existing in comment_bodies):
            seen_heads.add(reviewed)
            continue
        for lane in lanes:
            if not terminal_audit_trailer_verdict(lane, body):
                continue
            if not trusted_comment_author(lane, author, body, comment.get("id"), reviewed):
                continue
            seen_heads.add(reviewed)
            heads.append(reviewed)
            break
    return heads


def audit_run_workflow_path(run: Mapping[str, Any]) -> str:
    return str(run.get("path") or run.get("workflow_path") or run.get("workflowPath") or "")


def audit_run_matches_pr_head(
    run: Mapping[str, Any],
    *,
    head_sha: str,
    pr_number: int | str,
) -> bool:
    run_head_sha = str(run.get("head_sha") or "")
    pull_requests = [
        item for item in run.get("pull_requests") or [] if isinstance(item, Mapping)
    ]
    for item in pull_requests:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("number") or "") != str(pr_number):
            continue
        pr_head = str(((item.get("head") or {}).get("sha")) or "")
        if pr_head and sha_matches(pr_head, head_sha):
            return True
        if run_head_sha and sha_matches(run_head_sha, head_sha):
            return True
    if pull_requests:
        return False
    if run_head_sha and sha_matches(run_head_sha, head_sha):
        return True
    return False


def _audit_lane_match_tokens(lane: Mapping[str, Any]) -> set[str]:
    tokens = [
        str(lane.get("id") or ""),
        str(lane.get("author_lane") or ""),
        str(lane.get("display_name") or ""),
    ]
    for label_key in ("done", "blocked"):
        label = str(lane.get(label_key) or "")
        for suffix in ("-audit-done", "-audit-blocked", "-done", "-blocked"):
            if label.endswith(suffix):
                tokens.append(label[: -len(suffix)])
    return {token.strip().lower().replace("_", "-") for token in tokens if token.strip()}


def audit_job_matches_lane(job: Mapping[str, Any], lane: Mapping[str, Any]) -> bool:
    name = str(job.get("name") or "").lower().replace("_", "-")
    return any(token in name for token in _audit_lane_match_tokens(lane))


def _audit_mapping_timestamp(item: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        value = str(item.get(key) or "")
        if value:
            return value
    return ""


def audit_run_queued_since(
    run: Mapping[str, Any],
    job: Mapping[str, Any] | None = None,
) -> str:
    if job is not None:
        job_time = _audit_mapping_timestamp(
            job,
            (
                "queued_at",
                "queuedAt",
                "started_at",
                "startedAt",
                "created_at",
                "createdAt",
                "completed_at",
                "completedAt",
            ),
        )
        if job_time:
            return job_time
    return _audit_mapping_timestamp(
        run,
        (
            "created_at",
            "createdAt",
            "queued_at",
            "queuedAt",
            "run_started_at",
            "runStartedAt",
            "started_at",
            "startedAt",
            "updated_at",
            "updatedAt",
        ),
    )


def audit_run_in_flight_detail_for_lane(
    entry: Mapping[str, Any],
    lane: Mapping[str, Any],
    *,
    head_sha: str,
    pr_number: int | str,
) -> AuditRunInFlight | None:
    run = entry.get("run") if isinstance(entry.get("run"), Mapping) else entry
    if not isinstance(run, Mapping):
        return None
    run_status = str(run.get("status") or "")
    if run_status not in AUDIT_RUN_NON_TERMINAL_STATUSES:
        return None
    workflows = parse_csv_set(str(lane.get("github_actions_workflows") or ""))
    if not workflow_path_matches(audit_run_workflow_path(run), workflows):
        return None
    if not audit_run_matches_pr_head(run, head_sha=head_sha, pr_number=pr_number):
        return None
    jobs = entry.get("jobs") if isinstance(entry.get("jobs"), list) else []
    non_terminal_jobs = [
        job
        for job in jobs
        if isinstance(job, Mapping)
        and (
            str(job.get("status") or "") in AUDIT_RUN_NON_TERMINAL_STATUSES
            or (str(job.get("status") or "") != "completed" and job.get("conclusion") is None)
        )
    ]
    if non_terminal_jobs:
        for job in non_terminal_jobs:
            if audit_job_matches_lane(job, lane):
                return AuditRunInFlight(
                    run_id=str(run.get("id") or ""),
                    job_name=str(job.get("name") or ""),
                    queued_since=audit_run_queued_since(run, job),
                    run_status=run_status,
                    job_status=str(job.get("status") or ""),
                    job_conclusion=str(job.get("conclusion") or ""),
                )
        return None
    if entry.get("jobs_fetch_failed") or not jobs:
        return AuditRunInFlight(
            run_id=str(run.get("id") or ""),
            job_name="jobs unavailable",
            queued_since=audit_run_queued_since(run),
            run_status=run_status,
            job_status="unknown",
            job_conclusion="",
        )
    return None


def audit_run_in_flight_for_lane(
    entry: Mapping[str, Any],
    lane: Mapping[str, Any],
    *,
    head_sha: str,
    pr_number: int | str,
) -> bool:
    return (
        audit_run_in_flight_detail_for_lane(
            entry,
            lane,
            head_sha=head_sha,
            pr_number=pr_number,
        )
        is not None
    )


def _pr_item_matches_head(
    item: Mapping[str, Any],
    *,
    issue_number: int,
    head_sha: str,
    fallback_head_sha: str = "",
) -> bool:
    if str(item.get("number") or "") != str(issue_number):
        return False
    pr_head = str(((item.get("head") or {}).get("sha")) or "")
    if pr_head:
        return sha_matches(pr_head, head_sha)
    return bool(fallback_head_sha) and sha_matches(fallback_head_sha, head_sha)


def fetch_actions_run(
    repo: str,
    run_id: str,
    *,
    tokens: Sequence[GitHubToken],
) -> dict[str, Any]:
    response = github_request_with_fallback(
        "GET",
        f"/repos/{repo}/actions/runs/{run_id}",
        tokens=tokens,
    )
    prs, rsha = (response.get("pull_requests"), response.get("head_sha")) if isinstance(response, dict) else (None, None)
    if not isinstance(response, dict) or not (isinstance(response.get("path"), str) and response["path"].strip() and isinstance(response.get("event"), str) and response["event"].strip()) or ("id" in response and not (type(response["id"]) is int and response["id"] > 0 and str(response["id"]) == str(run_id))) or (prs is not None and (not isinstance(prs, list) or not all(isinstance(i, dict) and type(i.get("number")) is int and i["number"] > 0 and ("head" not in i or (isinstance(i.get("head"), dict) and isinstance(i["head"].get("sha"), str) and re.fullmatch(r"[0-9a-f]{40}", i["head"]["sha"]))) for i in prs))) or (rsha is not None and not (isinstance(rsha, str) and re.fullmatch(r"[0-9a-f]{40}", rsha))) or (not prs and rsha is None) or (response["path"] == _load_audit_publication().WORKFLOW and not (type(response.get("id")) is int and response["id"] > 0 and str(response["id"]) == str(run_id) and type(response.get("run_attempt")) is int and response["run_attempt"] > 0 and all(isinstance(response.get(k), str) and response[k].strip() for k in ("name", "status", "head_branch", "head_sha")) and response["status"] == "completed" and isinstance(response.get("conclusion"), str) and bool(response["conclusion"].strip()) and isinstance(response.get("repository"), dict) and type(response["repository"].get("id")) is int and response["repository"]["id"] > 0 and isinstance(response["repository"].get("full_name"), str) and bool(response["repository"]["full_name"].strip()) and isinstance(response.get("head_repository"), dict) and type(response["head_repository"].get("id")) is int and response["head_repository"]["id"] > 0)):
        raise RuntimeError(f"actions run {run_id} returned invalid payload")
    return response


def fetch_pull_requests_for_commit(
    repo: str,
    head_sha: str,
    *,
    tokens: Sequence[GitHubToken],
) -> list[dict[str, Any]]:
    response = github_request_with_fallback(
        "GET",
        f"/repos/{repo}/commits/{head_sha}/pulls?per_page=100",
        tokens=tokens,
    )
    if not isinstance(response, list) or not all(isinstance(i, dict) and type(i.get("number")) is int and i["number"] > 0 and isinstance(i.get("head"), dict) and isinstance(i["head"].get("sha"), str) and re.fullmatch(r"[0-9a-f]{40}", i["head"]["sha"]) for i in response):
        raise RuntimeError(f"commit {head_sha} pulls returned invalid payload")
    return response


def fetch_actions_run_jobs(
    repo: str,
    run_id: str,
    *,
    tokens: Sequence[GitHubToken],
) -> list[Any]:
    result = github_request_with_fallback(
        "GET",
        f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100",
        tokens=tokens,
    )
    if not isinstance(result, dict) or type(tc := result.get("total_count")) is not int or not (1 <= tc <= 100):
        raise RuntimeError(
            f"actions run {run_id} jobs exceeded limit or returned invalid payload"
        )
    jobs = result.get("jobs")
    if not isinstance(jobs, list) or len(jobs) != tc or not all(isinstance(j, dict) and isinstance(j.get("name"), str) and j["name"].strip() and type(j.get("run_id")) is int and j["run_id"] > 0 and str(j["run_id"]) == str(run_id) and j.get("status") == "completed" and isinstance(j.get("conclusion"), str) and bool(j["conclusion"].strip()) for j in jobs):
        raise RuntimeError(f"actions run {run_id} jobs payload missing jobs list")
    return list(jobs)


def _load_audit_publication() -> Any:
    if __package__:
        try:
            from . import audit_publication
            return audit_publication
        except ImportError:  # pragma: no cover - copied tools fallback
            pass
    import audit_publication  # type: ignore
    return audit_publication


class GitHubActionsAttestationCache:
    """Per-invocation cache for GitHub Actions attestation API lookups."""

    def __init__(
        self,
        *,
        repo: str,
        tokens: Sequence[GitHubToken],
        actions_run_lookup: Optional[Callable[[str], Mapping[str, Any]]] = None,
        commit_pull_requests_lookup: Optional[
            Callable[[str], Sequence[Mapping[str, Any]]]
        ] = None,
        repository_lookup: Optional[Callable[[], Mapping[str, Any]]] = None,
        jobs_lookup: Optional[Callable[[str], Sequence[Mapping[str, Any]]]] = None,
        pull_request_lookup: Optional[Callable[[int], Mapping[str, Any]]] = None,
    ) -> None:
        self._repo = repo
        self._tokens = tuple(token for token in tokens if token.value)
        self._actions_run_lookup = actions_run_lookup
        self._commit_pull_requests_lookup = commit_pull_requests_lookup
        self._repository_lookup = repository_lookup
        self._jobs_lookup = jobs_lookup
        self._pull_request_lookup, self._pull_requests = pull_request_lookup, {}
        self._runs: dict[str, dict[str, Any]] = {}
        self._jobs: dict[str, list[Any]] = {}
        self._commit_pulls: dict[str, list[Mapping[str, Any]]] = {}
        self._repository: Optional[dict[str, Any]] = None
        self._repository_loaded = False

    def actions_run(self, run_id: str) -> dict[str, Any]:
        key = str(run_id)
        if key not in self._runs:
            if self._actions_run_lookup is not None:
                run = dict(self._actions_run_lookup(key))
            else:
                run = fetch_actions_run(self._repo, key, tokens=self._tokens)
            self._runs[key] = run
        return dict(self._runs[key])

    def jobs(self, run_id: str) -> list[Any]:
        key = str(run_id)
        if key not in self._jobs:
            if self._jobs_lookup is not None:
                jobs = list(self._jobs_lookup(key))
            else:
                jobs = fetch_actions_run_jobs(self._repo, key, tokens=self._tokens)
            self._jobs[key] = jobs
        return list(self._jobs[key])

    def commit_pull_requests(self, head_sha: str) -> list[Mapping[str, Any]]:
        key = str(head_sha)
        if key not in self._commit_pulls:
            if self._commit_pull_requests_lookup is not None:
                pulls = list(self._commit_pull_requests_lookup(key))
            else:
                pulls = fetch_pull_requests_for_commit(
                    self._repo, key, tokens=self._tokens
                )
            self._commit_pulls[key] = pulls
        return list(self._commit_pulls[key])

    def repository(self) -> dict[str, Any]:
        if not self._repository_loaded:
            if self._repository_lookup is not None:
                payload = self._repository_lookup()
            else:
                payload = github_request_with_fallback(
                    "GET",
                    f"/repos/{self._repo}",
                    tokens=self._tokens,
                )
            if not isinstance(payload, Mapping) or "id" not in payload or (self._repository_lookup is None and not (isinstance(payload.get("id"), int) and isinstance(payload.get("full_name"), str) and payload.get("full_name").strip() and isinstance(payload.get("default_branch"), str) and payload.get("default_branch").strip())):
                raise ValueError("unexpected repository payload")
            self._repository = dict(payload)
            self._repository_loaded = True
        return dict(self._repository or {})

    def pull_request(self, issue_number: int) -> dict[str, Any]:
        key = int(issue_number)
        if key not in self._pull_requests:
            raw = self._pull_request_lookup(key) if self._pull_request_lookup is not None else github_request_with_fallback("GET", f"/repos/{self._repo}/pulls/{key}", tokens=self._tokens)
            if not isinstance(raw, Mapping) or not isinstance(raw.get("head"), Mapping) or not isinstance((raw.get("head") or {}).get("repo"), Mapping) or not isinstance(((raw.get("head") or {}).get("repo") or {}).get("id"), int) or not isinstance(raw.get("base"), Mapping) or not (isinstance((raw.get("base") or {}).get("ref"), str) and raw["base"]["ref"].strip()):
                raise ValueError("unexpected pull request payload")
            self._pull_requests[key] = dict(raw)
        return dict(self._pull_requests[key])

    def run_predates_base_change(self, run_id: object, *, cutoff_ts: float, pr_number: object, head_sha: str, base_ref: str, base_sha_ok: Callable[[object], bool], expected_id: Optional[int] = None, err_flag: Optional[list[int]] = None) -> bool:
        from datetime import datetime
        if not run_id:
            return True
        try:
            ro = self.actions_run(str(run_id))
            rt = dt.timestamp() if isinstance(ro, Mapping) and (dt := datetime.fromisoformat(str(ro.get("created_at") or "").strip().replace("Z", "+00:00"))).tzinfo is not None else None
        except Exception:
            ro, rt = None, None
        prs, ev, sh = (ro.get("pull_requests"), str(ro.get("event") or "").strip(), re.compile(r"[0-9a-f]{40}").fullmatch) if isinstance(ro, Mapping) else (None, "", None)
        if not isinstance(ro, Mapping) or (expected_id is not None and str(ro.get("id")) != str(expected_id)) or rt is None or (rt > cutoff_ts and ((prs is not None and not isinstance(prs, list)) or (bool(prs) and any(not isinstance(p, Mapping) or not str(p.get("number") or "").isdigit() or (str(p.get("number")) == str(pr_number) and not (base_ref and all(isinstance(d := p.get(k), Mapping) and isinstance(s := d.get("sha"), str) and sh(s.strip().lower()) for k in ("head", "base")) and isinstance(r := p["base"].get("ref"), str) and r.strip())) for p in prs)) or (not prs and not (isinstance(rs := ro.get("head_sha"), str) and sh(rs.strip().lower()))))):
            if err_flag is not None:
                err_flag[0] = 2
            return True
        if rt <= cutoff_ts or not prs:
            return rt <= cutoff_ts or (ev != "repository_dispatch" and ro["head_sha"].strip().lower() != head_sha.lower())
        mp = [p for p in prs if str(p["number"]) == str(pr_number)]
        return not mp or any(p["head"]["sha"].strip().lower() != head_sha.lower() or p["base"]["ref"].strip() != base_ref or not base_sha_ok(p["base"]["sha"]) for p in mp)

    def lookup_kwargs(self) -> dict[str, Any]:
        return {
            "actions_run_lookup": self.actions_run,
            "commit_pull_requests_lookup": self.commit_pull_requests,
            "repository_lookup": self.repository,
            "jobs_lookup": self.jobs,
        }


def github_actions_comment_attested(
    *,
    repo: str,
    body: str,
    comment_id: int | str | None = None,
    issue_number: int,
    head_sha: str,
    workflow_paths: Sequence[str],
    tokens: Sequence[GitHubToken],
    actions_run_lookup: Optional[Callable[[str], Mapping[str, Any]]] = None,
    commit_pull_requests_lookup: Optional[Callable[[str], Sequence[Mapping[str, Any]]]] = None,
    repository_lookup: Optional[Callable[[], Mapping[str, Any]]] = None,
    jobs_lookup: Optional[Callable[[str], Sequence[Mapping[str, Any]]]] = None,
    pull_request_lookup: Optional[Callable[[int], Mapping[str, Any]]] = None,
) -> bool:
    """Return whether a github-actions[bot] audit comment is tied to this PR head."""
    trusted_workflows = tuple(parse_csv_set(",".join(workflow_paths)))
    token_list = tuple(token for token in tokens if token.value)
    marker = parse_audit_run_marker(body)
    comment_id_text = str(comment_id or "").strip()
    if not trusted_workflows or not token_list or marker is None or not head_sha:
        return False
    if not comment_id_text or marker.comment_id != comment_id_text:
        return False
    if not audit_run_marker_body_digest_matches(body):
        return False
    try:
        audit_publication = _load_audit_publication()
    except Exception:
        return False
    if audit_publication.MARKER in body:
        if not workflow_path_matches(audit_publication.WORKFLOW, trusted_workflows):
            return False
        try:
            publication_metadata = audit_publication.metadata(body)
        except Exception:
            return False
        if (
            publication_metadata["pr_number"] != issue_number
            or publication_metadata["head_sha_start"] != head_sha
            or publication_metadata["head_sha_end"] != head_sha
        ):
            return False
    else:
        reviewed_sha = extract_reviewed_sha(body)
        if reviewed_sha and not sha_matches(reviewed_sha, head_sha):
            return False
    try:
        if actions_run_lookup is None:
            run = fetch_actions_run(repo, marker.run_id, tokens=token_list)
        else:
            run = dict(actions_run_lookup(marker.run_id))
    except Exception:
        return False

    path = str(run.get("path") or "")
    if not workflow_path_matches(path, trusted_workflows):
        return False
    # Repository-dispatch runs execute at the default-branch SHA, so their PR
    # binding is the canonical metadata/digest, not the run's source-code SHA.
    try:
        if audit_publication.MARKER in body and path != audit_publication.WORKFLOW:
            return False
        if path == audit_publication.WORKFLOW:
            if jobs_lookup is not None:
                jobs = list(jobs_lookup(marker.run_id))
            else:
                jobs = fetch_actions_run_jobs(repo, marker.run_id, tokens=token_list)
            run = {**run, "publication_jobs": jobs}
            repository = (
                repository_lookup()
                if repository_lookup is not None
                else github_request_with_fallback("GET", f"/repos/{repo}", tokens=token_list)
            )
            base_ref = None
            if isinstance(publication_metadata.get("base_ref"), str):
                pr_obj = pull_request_lookup(issue_number) if pull_request_lookup is not None else github_request_with_fallback("GET", f"/repos/{repo}/pulls/{issue_number}", tokens=token_list)
                if not (isinstance(pr_obj, Mapping) and (pr_obj.get("head") or {}).get("repo", {}).get("id") == repository.get("id")):
                    return False
                base_ref = str((pr_obj.get("base") or {}).get("ref") or "")
            return (
                audit_publication.attested(
                    body=body,
                    comment_id=comment_id,
                    repo=repo,
                    issue_number=issue_number,
                    head_sha=head_sha,
                    run=run,
                    repository=repository,
                    base_ref=base_ref,
                )
                and str(run.get("id")) == marker.run_id
            )
    except Exception:
        return False
    if str(run.get("event") or "") not in TRUSTED_ACTIONS_AUDIT_EVENTS:
        return False

    run_head_sha = str(run.get("head_sha") or "")
    pull_requests = run.get("pull_requests")
    if isinstance(pull_requests, list) and pull_requests:
        return any(
            isinstance(item, Mapping)
            and _pr_item_matches_head(
                item,
                issue_number=issue_number,
                head_sha=head_sha,
                fallback_head_sha=run_head_sha,
            )
            for item in pull_requests
        )
    if not run_head_sha or not sha_matches(run_head_sha, head_sha):
        return False

    try:
        if commit_pull_requests_lookup is None:
            associated_prs = fetch_pull_requests_for_commit(repo, run_head_sha, tokens=token_list)
        else:
            associated_prs = commit_pull_requests_lookup(run_head_sha)
    except Exception:
        return False
    return any(
        isinstance(item, Mapping)
        and _pr_item_matches_head(
            item,
            issue_number=issue_number,
            head_sha=head_sha,
            fallback_head_sha=run_head_sha,
        )
        for item in associated_prs
    )


def fetch_pull_request(
    repo: str,
    issue_number: int,
    *,
    token: Optional[str] = None,
    tokens: Optional[Sequence[GitHubToken]] = None,
) -> Dict[str, Any]:
    path = f"/repos/{repo}/pulls/{issue_number}"
    if tokens is not None:
        response = github_request_with_fallback("GET", path, tokens=tokens)
    else:
        if token is None:
            raise ValueError("token or tokens is required")
        response = github_request("GET", path, token=token)
    if not isinstance(response, dict):
        raise RuntimeError(f"GitHub API GET {path} returned an empty or non-object response")
    return response


def fetch_issue_labels(
    repo: str,
    issue_number: int,
    *,
    tokens: Sequence[GitHubToken],
) -> list[str]:
    response = github_request_with_fallback(
        "GET",
        f"/repos/{repo}/issues/{issue_number}",
        tokens=tokens,
    )
    if not isinstance(response, dict):
        raise RuntimeError("GitHub API issue lookup returned a non-object response")
    return [
        str(label.get("name") or "")
        for label in response.get("labels") or []
        if str(label.get("name") or "")
    ]


def fetch_issue_comments(
    repo: str,
    issue_number: int,
    *,
    tokens: Sequence[GitHubToken],
    page_cap: int,
    drift_retries: int = 0,
    drift_retry_delay_seconds: float = 0.0,
    sleep: Optional[Callable[[float], None]] = None,
) -> list[dict[str, Any]]:
    def fetch(page, size):
        return github_request_with_fallback(
            "GET",
            f"/repos/{repo}/issues/{issue_number}/comments?per_page={size}&page={page}",
            tokens=tokens,
            maximum_bytes=GITHUB_COMMENT_RESPONSE_BYTES,
            include_response_bytes=True,
        )
    return lineage_history(
        fetch,
        max_pages=min(page_cap, 8),
        return_raw=True,
        drift_retries=drift_retries,
        drift_retry_delay_seconds=drift_retry_delay_seconds,
        sleep=sleep,
    )


def apply_label_decision(
    repo: str,
    decision: LabelDecision,
    *,
    token: Optional[str] = None,
    tokens: Optional[Sequence[GitHubToken]] = None,
    remove_tokens: Optional[Sequence[GitHubToken]] = None,
    on_mutated: Optional[Callable[[], None]] = None,
) -> None:
    if tokens is None:
        if token is None:
            raise ValueError("token or tokens is required")
        tokens = (GitHubToken("GITHUB_TOKEN", token),)
    delete_tokens = tokens if remove_tokens is None else remove_tokens
    mutated = False
    try:
        github_request_with_fallback(
            "POST",
            f"/repos/{repo}/issues/{decision.issue_number}/labels",
            tokens=tokens,
            body={"labels": [decision.add_label]},
        )
        mutated = True
        for label in decision.remove_labels:
            removed = github_request_with_fallback(
                "DELETE",
                f"/repos/{repo}/issues/{decision.issue_number}/labels/{quote(label, safe='')}",
                tokens=delete_tokens,
                allow_missing=True,
            )
            if removed is not None:
                mutated = True
    finally:
        if mutated and on_mutated is not None:
            on_mutated()


def apply_or_log(repo: str, decision: LabelDecision, *, token: str, lane_name: str) -> None:
    """Apply a label decision; treat failures as non-fatal for informational lanes."""
    try:
        apply_label_decision(repo, decision, token=token)
        print(
            f"applied: add {decision.add_label}; remove "
            f"{', '.join(decision.remove_labels)} "
            f"on {repo}#{decision.issue_number} ({decision.reason})"
        )
    except Exception as exc:
        print(
            f"verdict (label apply skipped — {lane_name} lane is "
            f"non-blocking): add {decision.add_label}; remove "
            f"{', '.join(decision.remove_labels)} "
            f"on {repo}#{decision.issue_number} ({decision.reason})"
        )
        print(f"warn: could not apply label: {exc}", file=sys.stderr)
