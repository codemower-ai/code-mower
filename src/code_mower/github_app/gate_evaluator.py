"""Pure gate evaluation helpers: checks, identity, attestation, approval, size, verdicts, and P2-cap.

Extracted pure-function slices of GitHub App gate evaluation logic from
``code_mower.github_app.reconciler``. All helpers here are pure and free of
GitHub API/network calls or ``reconciler`` imports so subsequent evaluator
slices can build cleanly on top without circular dependencies.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from .. import audit_publication, p2_cap, pr_budget, vendor_families
from .. import auto_approve as cm_auto_approve
from ..participants import ALIASES as PARTICIPANT_ALIASES
from ..provider_registry import REFERENCE_PROVIDERS
from . import policy_parity, pr_ops_parity
from .gate_decisions import (
    DEFAULT_PROTECTED_PATH_PREFIXES,
    _as_non_negative_int,
    _has_explicit_file_line_counts,
    _is_test_file_path,
    _matches_protected_path,
    _snapshot_pure_deletion_exclusions,
    _triggers_test_integrity_guard,
    evaluate_snapshot_pr_budget,
)
from .gate_events import sanitize_builder_vendor
from .models import (
    DEFAULT_GATE_OVERRIDE_LABEL,
    ChangedFileMetadata,
    GateVerdict,
    PullRequestSnapshot,
    _normalize_changed_file_entry,
)
from .profiles import ALLOWED_GATE_STATUS_CONTEXTS

AUDIT_STATUS_PREFIX = "code-mower/audit/"
# Empty by default so PR-branch workflows (running as github-actions / github-actions[bot])
# can NEVER forge code-mower/audit/<lane> check-runs. Only dedicated non-github-actions
# reviewer/Cloud Gate Apps configured explicitly via trusted_audit_app_slugs are accepted.
DEFAULT_TRUSTED_AUDIT_APP_SLUGS: tuple[str, ...] = ()
DEFAULT_TRUSTED_AUDIT_CREATORS: tuple[str, ...] = ()
FORBIDDEN_TRUSTED_AUDIT_APP_SLUGS: frozenset[str] = frozenset(
    {"github-actions", "github-actions[bot]"}
)
FORBIDDEN_TRUSTED_AUDIT_CREATORS: frozenset[str] = frozenset(
    {"github-actions", "github-actions[bot]"}
)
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
    r"^(?:(?:codex|claude|devin|cursor|gitar|gemini|antigravity(?:-cli)?|grok|hermes|muse|aider|coderabbit)-(?:clear-stale|audit-labeler)"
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
        "external-bot",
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
_NON_AGENT_BUILDER_LANES: frozenset[str] = frozenset({"human", "external-bot"})


def _has_external_bot_label(labels: Sequence[str] | set[str]) -> bool:
    return any(lbl.lower().startswith("builder:") and _normalize_audit_lane(lbl.split(":", 1)[1].strip()) == pr_ops_parity.lineage_core.EXTERNAL_BOT_LANE for lbl in labels)


def _resolve_builder_vendor(labels: Sequence[str], *, external_bot_verified: bool = False) -> str | None:
    """Return canonical lowercase builder vendor when unambiguously identified."""
    raw_builders = [
        _normalize_audit_lane(lbl.split(":", 1)[1].strip())
        for lbl in labels
        if isinstance(lbl, str) and lbl.strip().lower().startswith("builder:")
    ]
    if any(b not in RECOGNIZED_BUILDER_LANES for b in raw_builders):
        return None
    builders = set(raw_builders)
    if len(builders) == 1:
        vendor = next(iter(builders))
        if vendor == pr_ops_parity.lineage_core.EXTERNAL_BOT_LANE and not external_bot_verified:
            return None
        return sanitize_builder_vendor(vendor)
    return "external-bot" if (not builders and external_bot_verified) else None


def _verified_external_bot_pr_author(pr_payload: Mapping[str, Any]) -> str | None:
    """Return canonical external-bot login only for allowlisted Bot PR authors."""
    user_obj = pr_payload.get("user")
    if not isinstance(user_obj, Mapping):
        return None
    bot_login = pr_ops_parity.lineage_core.normalize_external_bot_author(user_obj.get("login"))
    user_type = user_obj.get("type")
    return bot_login if (bot_login is not None and (user_type is None or str(user_type).strip() == "Bot")) else None


def _verified_external_bot_commit_author(row: Mapping[str, Any]) -> str | None:
    """Return canonical external-bot login ONLY for GitHub-signature-verified bot commits."""
    author_obj, committer_obj, commit_obj = row.get("author"), row.get("committer"), row.get("commit")
    if not (isinstance(author_obj, Mapping) and isinstance(committer_obj, Mapping) and isinstance(commit_obj, Mapping)):
        return None
    bot_login = pr_ops_parity.lineage_core.normalize_external_bot_author(author_obj.get("login"))
    author_type = author_obj.get("type")
    if bot_login is None or (author_type is not None and str(author_type).strip() != "Bot"):
        return None
    committer_login = str(committer_obj.get("login") or "").strip().lower()
    verification = commit_obj.get("verification")
    if (
        (committer_login != "web-flow" and pr_ops_parity.lineage_core.normalize_external_bot_author(committer_login) != bot_login)
        or not isinstance(verification, Mapping)
        or verification.get("verified") is not True
        or str(verification.get("reason") or "").strip().lower() != "valid"
    ):
        return None
    return bot_login


def _has_recognized_agent_builder_provenance(labels: Sequence[str]) -> bool:
    """Return True iff labels carry only recognized AI agent builder provenance (excluding human and external-bot)."""
    raw = [str(lbl).strip() for lbl in labels if str(lbl).strip().lower().startswith("builder:")]
    parsed = {_normalize_audit_lane(lbl.split(":", 1)[1].strip()) for lbl in raw}
    return bool(raw) and all(n in RECOGNIZED_BUILDER_LANES and n not in _NON_AGENT_BUILDER_LANES for n in parsed)


def _builder_vendors(labels: Sequence[str]) -> tuple[str, ...]:
    return tuple(label[8:].strip().lower() for label in labels if label.lower().startswith("builder:"))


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
NON_TERMINAL_CHECK_STATUSES = frozenset({"queued", "requested", "waiting", "pending", "in_progress"})
PASSING_CHECK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
FAILING_CHECK_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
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


def _allow_solo_org(repo_policy: policy_parity.RepoPolicy | None, *, repo_owner_type: str = "") -> bool:
    return (
        repo_policy is not None
        and repo_policy.policy_error is None
        and repo_policy.from_default_branch_config is True
        and repo_policy.policy_profile == "solo"
        and str(repo_owner_type or "").strip().lower() == "organization"
    )


def has_exact_head_owner_gate_override(
    timeline_events: Sequence[Mapping[str, Any]],
    *,
    labels: Sequence[str],
    head_sha: str,
    owner_logins: Sequence[str] | frozenset[str],
    override_label: str = DEFAULT_GATE_OVERRIDE_LABEL,
    pr_author: str | None = None,
    repo: str | None = None,
    allow_solo_org: bool = False,
) -> bool:
    """Return True iff a configured owner applied ``override_label`` strictly for exact ``head_sha``."""
    target_sha = str(head_sha or "").strip().lower()
    target_label = str(override_label or "").strip().lower()
    author_lower = str(pr_author or "").strip().lower()
    raw_owners = frozenset(u for raw in owner_logins if (u := str(raw).strip().lower()) and u != "todo_owner_login")
    repo_owner = str(repo or "").strip().split("/", 1)[0].lower() if "/" in str(repo or "") else ""
    allow_solo_self = (
        len(raw_owners) == 1
        and bool(repo_owner)
        and _has_recognized_agent_builder_provenance(labels)
        and (allow_solo_org is True or next(iter(raw_owners)) == repo_owner)
    )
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


def _snapshot_changed_paths(snapshot: PullRequestSnapshot) -> tuple[str, ...] | None:
    if snapshot.changed_files is None or snapshot.changed_files_incomplete or snapshot.changed_files_count not in (None, len(snapshot.changed_files)): return None  # noqa: E701
    paths: list[str] = []
    for raw in snapshot.changed_files:
        if isinstance(raw, str): fn, st, prev = raw, "modified", None  # noqa: E701
        elif isinstance(raw, ChangedFileMetadata): fn, st, prev = raw.filename, raw.status, raw.previous_filename  # noqa: E701
        elif isinstance(raw, Mapping): fn, st, prev = raw.get("filename"), raw.get("status") or "modified", raw.get("previous_filename")  # noqa: E701
        elif isinstance(raw, tuple) and raw: fn, st, prev = raw[0], (raw[1] if len(raw) > 1 and raw[1] is not None else "modified"), (raw[4] if len(raw) > 4 else None)  # noqa: E701
        else: return None  # noqa: E701
        if type(fn) is not str or not fn or fn != fn.strip() or (prev is not None and (type(prev) is not str or not prev or prev != prev.strip())) or (str(st).strip().lower() in {"renamed", "copied"} and prev is None): return None  # noqa: E701
        paths.extend((fn, prev) if prev is not None else (fn,))
    return tuple(paths)


def _pr_size_guardrail(snapshot: PullRequestSnapshot, repo_owner: str) -> GateVerdict | None:
    policy = snapshot.repo_policy
    if policy is None or (policy.max_pr_lines is None and policy.max_pr_files is None):
        return None
    entries = None if snapshot.changed_files_incomplete else snapshot.changed_files
    files = _as_non_negative_int(snapshot.pr_changed_files)
    if files is None:
        files = _as_non_negative_int(snapshot.changed_files_count)
    if files is None and entries is not None:
        files = len(entries)
    lines = _as_non_negative_int(snapshot.pr_changed_lines)
    if lines is None and policy.max_pr_lines is not None:
        added, deleted = _as_non_negative_int(snapshot.additions), _as_non_negative_int(snapshot.deletions)
        if added is not None and deleted is not None:
            lines = added + deleted
        elif entries is not None:
            normalized = [_normalize_changed_file_entry(item) for item in entries]
            if all(_has_explicit_file_line_counts(entry) for entry in normalized):
                lines = sum(entry.additions + entry.deletions for entry in normalized if entry is not None)

    excluded_deleted_lines, excluded_deleted_files = _snapshot_pure_deletion_exclusions(snapshot)
    effective_lines = (lines - excluded_deleted_lines) if lines is not None else None
    effective_files = (files - excluded_deleted_files) if files is not None else None
    limits = (
        (effective_lines, policy.max_pr_lines, "LOC", "max_pr_lines", excluded_deleted_lines, "deleted-file LOC"),
        (effective_files, policy.max_pr_files, "files", "max_pr_files", excluded_deleted_files, "removed files"),
    )
    if all(limit is None or (count is not None and count <= limit) for count, limit, _, _, _, _ in limits):
        return None
    if not snapshot.owner_changes_requested and not snapshot.invalid_gate_override_reason:
        override_label = snapshot.gate_override_label.strip().lower()
        if snapshot.owner_approved and override_label and any(lbl.strip().lower() == override_label for lbl in snapshot.labels):
            return None
        owners = policy_parity.merge_decision_authorities(policy.owner_logins, snapshot.owner_logins)
        allow_solo_self = _has_recognized_agent_builder_provenance(snapshot.labels)
        allow_solo_org = _allow_solo_org(policy, repo_owner_type=snapshot.repo_owner_type)
        if policy_parity.has_exact_head_pr_size_waiver(
            snapshot.comments, authorities=policy_parity.effective_decision_authorities(snapshot, owners=owners),
            owner_authorities=owners, head_sha=snapshot.head_sha, pr_author=snapshot.author, base_ref=snapshot.base_ref,
            base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at,
            allow_solo_owner_self=allow_solo_self, repo_owner=repo_owner,
            allow_solo_org=allow_solo_org,
        ) or policy_parity.has_control_plane_resolve(snapshot, "pr_size", allow_solo_owner_self=allow_solo_self, allow_solo_org=allow_solo_org):
            return None
    for count, limit, unit, key, excluded, excluded_unit in limits:
        if limit is not None and count is not None and count > limit:
            if excluded > 0:
                description = (
                    f"PR size {count} non-deletion {unit} ({excluded} {excluded_unit} excluded) "
                    f"exceeds {key}={limit} — split PR or request owner exception"
                )
            else:
                description = f"PR size {count} {unit} exceeds {key}={limit} — split PR or request owner exception"
            return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "failure", description[:140], reasons=("pr_size_exceeded",))
    description = f"Policy evidence unavailable: PR size metadata missing for {snapshot.head_sha[:7]}."
    return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "pending", description[:140], reasons=("pr_size_metadata_unavailable",))


def extract_exact_head_audit_verdicts(
    snapshot: PullRequestSnapshot,
    *,
    trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
) -> dict[str, str]:
    """Extract lane audit verdicts strictly bound to ``snapshot.head_sha``.

    Accepted exact-HEAD evidence source:
    - Authenticated check runs on ``snapshot.head_sha`` with name
      ``code-mower/audit/<lane>`` owned by an explicitly configured
      ``trusted_audit_app_slugs`` identity (empty ``()`` by default so
      PR-branch ``github-actions`` workflows can never forge audit verdicts).

    PR labels (``<lane>-audit-done``), commit statuses, publication comments,
    and unauthenticated check runs are never accepted as exact-HEAD proof.
    """

    target_sha = snapshot.head_sha.lower()
    pr_author_lower = str(snapshot.author or "").strip().lower()
    trusted_app_slugs_lower, trusted_creators_lower = validate_trusted_audit_identities(
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
    )
    verdicts: dict[str, str] = {}

    eff_owners = policy_parity.merge_decision_authorities(snapshot.repo_policy.owner_logins if snapshot.repo_policy is not None else (), snapshot.owner_logins)
    eff_auth = policy_parity.effective_decision_authorities(snapshot, owners=eff_owners)
    repo_owner = snapshot.repo.split("/", 1)[0].lower() if "/" in snapshot.repo else ""
    allow_solo_self = _has_recognized_agent_builder_provenance(snapshot.labels)
    allow_solo_org = _allow_solo_org(snapshot.repo_policy, repo_owner_type=snapshot.repo_owner_type)
    comment_records, _ = policy_parity.collect_trusted_decisions(snapshot.comments, authorities=eff_auth, owner_authorities=eff_owners, head_sha=target_sha, pr_author=snapshot.author, base_ref=snapshot.base_ref, base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at, allow_solo_owner_self=allow_solo_self, repo_owner=repo_owner, allow_solo_org=allow_solo_org)
    cp_records, _ = policy_parity.collect_control_plane_decisions(snapshot, allow_solo_owner_self=allow_solo_self, allow_solo_org=allow_solo_org)
    decision_records = (*comment_records, *cp_records)
    blk_sevs = policy_parity.effective_snapshot_blocker_severities(snapshot, _snapshot_changed_paths(snapshot))

    # Authenticated exact-HEAD check runs (latest per lane by execution recency:
    # started_at/id, NOT completed_at first so an in-progress/queued rerun overrides
    # a stale completed run).
    latest_check_by_lane: dict[str, tuple[tuple[str, int, int], str, Mapping[str, Any]]] = {}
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
        if isinstance(out := run.get("output"), Mapping) and (tm := policy_parity._CHECK_RUN_TITLE_RE.fullmatch(str(out.get("title") or ""))) is not None and int(tm.group("pr")) != snapshot.pr_number:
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
            latest_check_by_lane[lane] = (cand_key, mapped, run)
    for lane, (_key, mapped, run) in latest_check_by_lane.items():
        if mapped == "blocked" and str(run.get("status") or "").lower() == "completed" and str(run.get("conclusion") or "").lower() == "failure" and policy_parity.is_blocked_check_run_waived(run, lane=lane, pr_number=snapshot.pr_number, head_sha=target_sha, decision_records=decision_records, norm_lane=_normalize_audit_product_lane, latest_base_change_at=snapshot.latest_base_change_at, blocker_severities=blk_sevs):
            mapped = "pass"
        verdicts[lane] = _merge_lane_state(verdicts.get(lane), mapped)

    return verdicts


def _evaluate_optional_auto_approve(snapshot: PullRequestSnapshot, *, verdict: GateVerdict, scorecard=None, now=None, **audit_trust) -> cm_auto_approve.AutoApproveDecision:
    policy = snapshot.repo_policy
    if (policy is None or policy.policy_error is not None or policy.from_default_branch_config is not True
            or policy.auto_approve is None or not policy.auto_approve.enabled):
        return cm_auto_approve.evaluate_auto_approve_eligibility(
            cm_auto_approve.AutoApprovePolicy(), changed_paths=None, diff_bytes=None, ci_passed=False, peer_verdicts=(), scorecard=None)
    peers = extract_exact_head_audit_verdicts(snapshot, **audit_trust)
    builders, raw = _builder_vendors(snapshot.labels), snapshot.changed_files or ()
    files = [entry for item in raw if (entry := _normalize_changed_file_entry(item)) is not None]
    complete = not snapshot.changed_files_incomplete and len(files) == len(raw) and snapshot.changed_files_count in (None, len(files))
    return cm_auto_approve.evaluate_auto_approve_eligibility(
        policy.auto_approve, repo=snapshot.repo, repo_protected_paths=policy.protected_paths, scorecard=scorecard, now=now,
        changed_paths=[p for f in files for p in (f.filename, f.previous_filename) if p] if complete else None,
        deleted_paths=[f.filename for f in files if f.status == "removed"],
        test_deletions_detected=any(_triggers_test_integrity_guard(f) for f in files),
        diff_bytes=snapshot.diff_bytes, ci_passed=verdict.state == "success",
        peer_verdicts=[cm_auto_approve.PeerAuditVerdict(k, v) for k, v in peers.items()],
        builder=builders[0] if builders else None, contributors=builders)


def _compute_p2_cap_context(snapshot: PullRequestSnapshot, *, label_set: set[str], blocked_head_lanes: Sequence[str], pub_blocked_lanes: frozenset[str], exact_head_verdicts: Mapping[str, str], p2_entries: Sequence[policy_parity.P2RoundEntry], require_changed_files: bool, protected_paths: Sequence[str], has_test_integrity_approval: bool, trusted_audit_creators: Sequence[str] | frozenset[str]) -> tuple[p2_cap.P2CapEvaluation, tuple[str, ...], tuple[str, ...], tuple[str, ...]] | GateVerdict | None:
    if snapshot.repo_policy is None or (req_info := policy_parity.required_p2_lanes(label_set, blocked_head_lanes=blocked_head_lanes, norm_builder=_normalize_audit_lane, norm_product=_normalize_audit_product_lane, recognized_builders=RECOGNIZED_BUILDER_LANES)) is None:
        return None
    if _has_external_bot_label(label_set) and not snapshot.external_bot_verified:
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
    prot_hits = tuple(sorted({p for e in nfiles for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if _matches_protected_path(p, protected_paths)}))
    test_hits = sorted({(e.previous_filename if e.previous_filename and _is_test_file_path(e.previous_filename) and not _is_test_file_path(e.filename) else e.filename) for e in nfiles if _triggers_test_integrity_guard(e)})
    if test_hits and not has_test_integrity_approval:
        return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "failure", f"Owner action required: test integrity guard triggered ({', '.join(test_hits[:2])})."[:140], reasons=("test_integrity_guard_triggered",))
    latest_head_p2: dict[str, tuple[tuple[tuple[int, float], int, int], str]] = {}
    for e in p2_entries:
        if e.head_sha == snapshot.head_sha.lower():
            pts = policy_parity.p2_cap._parse_timestamp(e.timestamp)
            key = (pts, e.comment_id, e.order_index)
            if pts[0] != 1: latest_head_p2[e.lane] = (((2, float("inf")), 0, 0), "blocked")  # noqa: E701
            elif e.lane not in latest_head_p2 or key >= latest_head_p2[e.lane][0]: latest_head_p2[e.lane] = (key, e.verdict)  # noqa: E701
    pr_bound_passes = {ln for ln, (_k, v) in latest_head_p2.items() if v == "pass"}
    return p2_eval, prot_hits, tuple(sorted(ln for ln, st in exact_head_verdicts.items() if st == "pass" and ln in pr_bound_passes and not excl(ln))), (*trusted_audit_creators, snapshot.app_bot_login, *snapshot.owner_logins, *(snapshot.repo_policy.owner_logins if snapshot.repo_policy else ()))


def _count_p2_rounds_for_telemetry(
    snapshot: PullRequestSnapshot, *, label_set: set[str], blocked_head_lanes: Sequence[str],
    p2_entries: Sequence[policy_parity.P2RoundEntry], passing_checks: bool,
) -> int | None:
    if snapshot.repo_policy is None or snapshot.repo_policy.p2_round_limit is None or not passing_checks or not p2_entries:
        return None
    req_info = policy_parity.required_p2_lanes(label_set, blocked_head_lanes=blocked_head_lanes, norm_builder=_normalize_audit_lane, norm_product=_normalize_audit_product_lane, recognized_builders=RECOGNIZED_BUILDER_LANES)
    if req_info is None:
        return None
    ev = policy_parity.evaluate_p2_history(p2_entries, current_head_sha=snapshot.head_sha, repo_policy=snapshot.repo_policy, required_lanes=req_info[0], current_ci_passed=True, round_diffs=snapshot.p2_round_diffs, round_ci_passed=snapshot.p2_round_ci_passed, allow_below_limit=True)
    return min(99, max(0, ev.counted_rounds)) if ev is not None else None


def _evaluate_p2_cap_override(snapshot: PullRequestSnapshot, *, label_set: set[str], blocked_head_lanes: Sequence[str], pub_blocked_lanes: frozenset[str], exact_head_verdicts: Mapping[str, str], p2_entries: Sequence[policy_parity.P2RoundEntry], require_changed_files: bool, protected_paths: Sequence[str], has_test_integrity_approval: bool, trusted_audit_creators: frozenset[str]) -> GateVerdict | None:
    ctx = _compute_p2_cap_context(snapshot, label_set=label_set, blocked_head_lanes=blocked_head_lanes, pub_blocked_lanes=pub_blocked_lanes, exact_head_verdicts=exact_head_verdicts, p2_entries=p2_entries, require_changed_files=require_changed_files, protected_paths=protected_paths, has_test_integrity_approval=has_test_integrity_approval, trusted_audit_creators=trusted_audit_creators)
    if ctx is None or isinstance(ctx, GateVerdict):
        return ctx
    p2_eval, prot_hits, independent_passed, trusted_authors = ctx
    out = policy_parity.resolve_p2_cap_verdict(p2_eval, comments=snapshot.comments, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, protected_hits=prot_hits, independent_passed=independent_passed, trusted_authors=trusted_authors, base_ref=snapshot.base_ref, base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at)
    return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, out[0], out[1], reasons=out[2], p2_round=min(99, max(0, p2_eval.counted_rounds))) if out else None


def _evaluate_ci_evidence(
    snapshot: PullRequestSnapshot,
) -> tuple[list[str], list[str], list[str]]:
    """Classify non-gate exact-HEAD check runs and latest commit statuses into failing/pending/passing."""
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

    return failing_checks, pending_checks, passing_checks


def _resolve_builder_and_needed_lanes(
    snapshot: PullRequestSnapshot,
    label_set: set[str],
) -> tuple[set[str], list[str]] | GateVerdict:
    """Resolve strict builder provenance and explicitly requested ``needs-*-{audit,review}`` lanes."""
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

    if not parsed_builder_lanes or unknown_builder_labels or (
        pr_ops_parity.lineage_core.EXTERNAL_BOT_LANE in parsed_builder_lanes
        and (
            not snapshot.external_bot_verified
            or pr_ops_parity.lineage_core.normalize_external_bot_author(snapshot.author) is None
            or len(parsed_builder_lanes) != 1
        )
    ):
        detail = (
            f"unrecognized builder label(s): {', '.join(sorted(unknown_builder_labels)[:3])}"
            if unknown_builder_labels
            else (
                "unverified or mixed builder:external-bot provenance"
                if pr_ops_parity.lineage_core.EXTERNAL_BOT_LANE in parsed_builder_lanes
                else "missing recognized builder:<lane> label"
            )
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
    # builder:human and builder:external-bot establish non-LLM provenance without excluding AI audit lanes.
    builder_lanes = parsed_builder_lanes - _NON_AGENT_BUILDER_LANES
    needed_lanes_set: set[str] = set()
    for label in label_set:
        if not label.startswith("needs-"):
            continue
        for suffix in ("-audit", "-review"):
            if label.endswith(suffix):
                lane_norm = _normalize_audit_product_lane(label[len("needs-") : -len(suffix)])
                if lane_norm:
                    needed_lanes_set.add(lane_norm)
                break
    return builder_lanes, sorted(needed_lanes_set)


def _evaluate_audit_verdicts_and_p2_cap(
    snapshot: PullRequestSnapshot,
    *,
    label_set: set[str],
    repo_owner: str,
    ci_satisfied: bool,
    effective_protected_paths: Sequence[str],
    trusted_audit_app_slugs: Sequence[str] | frozenset[str],
    trusted_audit_creators: Sequence[str] | frozenset[str],
    require_changed_files: bool,
    owner_approval_labels: frozenset[str],
) -> tuple[dict[str, str], bool, bool] | GateVerdict:
    """Collect exact-HEAD audit verdicts, topic waivers, and resolve blocked / P2-cap verdicts."""
    target_sha = snapshot.head_sha.lower()
    exact_head_verdicts = extract_exact_head_audit_verdicts(
        snapshot,
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
    )
    trusted_app_slugs_lower, trusted_creators_lower = validate_trusted_audit_identities(
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
    )
    pr_author_lower = str(snapshot.author or "").strip().lower()
    is_trusted_cr = (
        (
            lambda r: _is_trusted_audit_check_run(
                r,
                pr_author=pr_author_lower,
                trusted_creators_lower=trusted_creators_lower,
                trusted_app_slugs_lower=trusted_app_slugs_lower,
            )
        )
        if trusted_app_slugs_lower
        else None
    )
    blk_sevs = policy_parity.effective_snapshot_blocker_severities(
        snapshot, _snapshot_changed_paths(snapshot)
    )
    p2_enabled = bool(snapshot.repo_policy and snapshot.repo_policy.p2_round_limit is not None)
    allow_solo_self = _has_recognized_agent_builder_provenance(snapshot.labels)
    allow_solo_org = _allow_solo_org(snapshot.repo_policy, repo_owner_type=snapshot.repo_owner_type)
    decision_waived_lanes, protected_path_waived, p2_entries, pub_blocked_lanes = (
        policy_parity.collect_publication_signals(
            snapshot,
            exact_head_verdicts=exact_head_verdicts,
            collect_p2_history=p2_enabled,
            norm_lane=_normalize_audit_product_lane,
            allow_solo_owner_self=allow_solo_self,
            repo_owner=repo_owner,
            allow_solo_org=allow_solo_org,
            is_trusted_check_run=is_trusted_cr,
            blocker_severities=blk_sevs,
        )
    )
    owners = policy_parity.merge_decision_authorities(
        snapshot.repo_policy.owner_logins if snapshot.repo_policy is not None else (),
        snapshot.owner_logins,
    )
    test_integrity_waived = policy_parity.has_exact_head_test_integrity_waiver(
        snapshot.comments,
        authorities=policy_parity.effective_decision_authorities(snapshot, owners=owners),
        owner_authorities=owners,
        head_sha=snapshot.head_sha,
        pr_author=snapshot.author,
        base_ref=snapshot.base_ref,
        base_sha=snapshot.base_sha,
        latest_base_change_at=snapshot.latest_base_change_at,
        allow_solo_owner_self=allow_solo_self,
        repo_owner=repo_owner,
        allow_solo_org=allow_solo_org,
    ) or policy_parity.has_control_plane_resolve(snapshot, "test_integrity", allow_solo_owner_self=allow_solo_self, allow_solo_org=allow_solo_org)
    blocked_labels = sorted(
        label
        for label in label_set
        if label.endswith(("-audit-blocked", "-review-blocked"))
        and _normalize_audit_product_lane(
            label.removesuffix("-audit-blocked").removesuffix("-review-blocked")
        )
        not in decision_waived_lanes
    )
    blocked_head_lanes = sorted(
        lane for lane, state in exact_head_verdicts.items() if state == "blocked"
    )
    if blocked_labels or blocked_head_lanes:
        structured_cr_lanes = (
            policy_parity.structured_blocked_check_run_lanes(
                snapshot,
                is_trusted_check_run=is_trusted_cr,
                norm_lane=_normalize_audit_product_lane,
                blocker_severities=blk_sevs,
            )
            if is_trusted_cr is not None
            else frozenset()
        )
        non_pub_runs = tuple(
            r
            for r in snapshot.check_runs
            if not (
                structured_cr_lanes
                and str(r.get("name") or "").strip().startswith(AUDIT_STATUS_PREFIX)
                and (not (rsha := str(r.get("head_sha") or "").strip().lower()) or rsha == target_sha)
                and _normalize_audit_product_lane(
                    str(r.get("name") or "").strip()[len(AUDIT_STATUS_PREFIX) :]
                )
                in structured_cr_lanes
            )
        )
        non_pub_states = extract_exact_head_audit_verdicts(
            replace(snapshot, check_runs=non_pub_runs),
            trusted_audit_app_slugs=trusted_audit_app_slugs,
            trusted_audit_creators=trusted_audit_creators,
        )
        has_test_approval = (
            snapshot.owner_approved
            or bool(owner_approval_labels and (label_set & owner_approval_labels))
            or (test_integrity_waived and not snapshot.owner_changes_requested)
        )
        if (
            p2_enabled
            and snapshot.repo_policy is not None
            and ci_satisfied
            and not any(st in {"blocked", "pending"} for st in non_pub_states.values())
            and set(blocked_head_lanes).issubset(pub_blocked_lanes)
            and (
                p2_v := _evaluate_p2_cap_override(
                    snapshot,
                    label_set=label_set,
                    blocked_head_lanes=blocked_head_lanes,
                    pub_blocked_lanes=pub_blocked_lanes,
                    exact_head_verdicts=exact_head_verdicts,
                    p2_entries=p2_entries,
                    require_changed_files=require_changed_files,
                    protected_paths=effective_protected_paths,
                    has_test_integrity_approval=has_test_approval,
                    trusted_audit_creators=frozenset(trusted_audit_creators),
                )
            )
            is not None
        ):
            return p2_v
        details = sorted(set(blocked_labels + [f"{lane}:blocked" for lane in blocked_head_lanes]))
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="failure",
            description=f"Audit blocked: {', '.join(details[:3])}",
            reasons=("audit_blocked",),
            p2_round=_count_p2_rounds_for_telemetry(
                snapshot,
                label_set=label_set,
                blocked_head_lanes=blocked_head_lanes,
                p2_entries=p2_entries,
                passing_checks=ci_satisfied,
            ),
        )
    return exact_head_verdicts, protected_path_waived, test_integrity_waived


def _evaluate_changed_files_guardrails(
    snapshot: PullRequestSnapshot,
    *,
    label_set: set[str],
    require_changed_files: bool,
    effective_protected_paths: Sequence[str],
    owner_approval_labels: frozenset[str],
    protected_path_waived: bool,
    test_integrity_waived: bool,
) -> GateVerdict | None:
    """Enforce changed-file completeness, protected-path approval, and test-integrity guardrails."""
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
        has_owner_approval = snapshot.owner_approved or bool(
            owner_approval_labels and (label_set & owner_approval_labels)
        )
        has_prot_approval = has_owner_approval or (
            protected_path_waived and not snapshot.owner_changes_requested
        )
        has_test_approval = has_owner_approval or (
            test_integrity_waived and not snapshot.owner_changes_requested
        )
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
    return None


def default_metadata_gate_evaluator(
    snapshot: PullRequestSnapshot,
    *,
    trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
    require_changed_files: bool = True,
    protected_path_prefixes: Sequence[str] = DEFAULT_PROTECTED_PATH_PREFIXES,
    owner_approval_labels: frozenset[str] = frozenset(),
    budget_thresholds: pr_budget.PrBudgetThresholds | None = None,
    scorecard=None,
    now=None,
) -> GateVerdict:
    verdict = _evaluate_metadata_gate_core(
        snapshot,
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
        require_changed_files=require_changed_files,
        protected_path_prefixes=protected_path_prefixes,
        owner_approval_labels=owner_approval_labels,
    )
    decision = _evaluate_optional_auto_approve(
        snapshot,
        verdict=verdict,
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
        scorecard=scorecard,
        now=now,
    )
    verdict = replace(
        verdict,
        auto_approve_eligible=decision.eligible,
        auto_approve_demoted=decision.demoted,
        auto_approve=decision.to_dict(),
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
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=f"{owner_holds[0]}: waiting on owner",
            reasons=("owner_hold_label",),
        )
    if snapshot.repo_policy is not None and snapshot.repo_policy.policy_error and not snapshot.invalid_gate_override_reason:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=f"Default-branch .code-mower/policy.yml policy unavailable ({snapshot.repo_policy.policy_error})."[:140],
            reasons=(snapshot.repo_policy.policy_error,),
        )
    repo_owner = snapshot.repo.split("/", 1)[0].lower() if "/" in snapshot.repo else ""
    size_verdict = _pr_size_guardrail(snapshot, repo_owner)
    if size_verdict and (not snapshot.invalid_gate_override_reason or "pr_size_exceeded" in size_verdict.reasons):
        return size_verdict
    if snapshot.invalid_gate_override_reason:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="failure",
            description=f"Owner gate override label is invalid or stale for {snapshot.head_sha[:7]}.",
            reasons=(snapshot.invalid_gate_override_reason,),
        )

    failing_checks, pending_checks, passing_checks = _evaluate_ci_evidence(snapshot)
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

    ci_required = True if snapshot.repo_policy is None else snapshot.repo_policy.ci_required
    ci_satisfied = bool(passing_checks) or not ci_required

    label_set = set(snapshot.labels)
    effective_protected_paths = (
        tuple(dict.fromkeys((*protected_path_prefixes, *snapshot.repo_policy.protected_paths)))
        if snapshot.repo_policy is not None
        else protected_path_prefixes
    )
    audit_res = _evaluate_audit_verdicts_and_p2_cap(
        snapshot,
        label_set=label_set,
        repo_owner=repo_owner,
        ci_satisfied=ci_satisfied,
        effective_protected_paths=effective_protected_paths,
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
        require_changed_files=require_changed_files,
        owner_approval_labels=owner_approval_labels,
    )
    if isinstance(audit_res, GateVerdict):
        return audit_res
    exact_head_verdicts, protected_path_waived, test_integrity_waived = audit_res

    if not ci_satisfied:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=f"Waiting for affirmative CI evidence on {snapshot.head_sha[:7]}.",
            reasons=("ci_missing",),
        )

    lane_res = _resolve_builder_and_needed_lanes(snapshot, label_set)
    if isinstance(lane_res, GateVerdict):
        return lane_res
    builder_lanes, needed_lanes = lane_res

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

    if needed_lanes:
        missing = [
            lane
            for lane in needed_lanes
            if not _excluded_by_builder(lane) and lane not in exact_head_passed
        ]
        if missing:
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

    guardrail_verdict = _evaluate_changed_files_guardrails(
        snapshot,
        label_set=label_set,
        require_changed_files=require_changed_files,
        effective_protected_paths=effective_protected_paths,
        owner_approval_labels=owner_approval_labels,
        protected_path_waived=protected_path_waived,
        test_integrity_waived=test_integrity_waived,
    )
    if guardrail_verdict is not None:
        return guardrail_verdict

    return GateVerdict(
        repo=snapshot.repo,
        pr_number=snapshot.pr_number,
        head_sha=snapshot.head_sha,
        state="success",
        description=f"Independent exact-HEAD gate passed ({', '.join(independent_passed)}).",
        reasons=("gate_passed",),
    )
