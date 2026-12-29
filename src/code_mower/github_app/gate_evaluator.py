"""Pure gate evaluation helpers: checks, identity, attestation, approval, size, verdicts, and P2-cap.

Extracted pure-function slices of GitHub App gate evaluation logic from
``code_mower.github_app.reconciler``. All helpers here are pure and free of
GitHub API/network calls or ``reconciler`` imports so subsequent evaluator
slices can build cleanly on top without circular dependencies.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .. import audit_publication, p2_cap, vendor_families
from .. import auto_approve as cm_auto_approve
from ..participants import ALIASES as PARTICIPANT_ALIASES
from ..provider_registry import REFERENCE_PROVIDERS
from . import policy_parity, pr_ops_parity
from .gate_decisions import (
    _as_non_negative_int,
    _has_explicit_file_line_counts,
    _is_test_file_path,
    _matches_protected_path,
    _triggers_test_integrity_guard,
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


_AUDIT_RUN_MARKER_RE = re.compile(
    r"<!--\s*CODE_MOWER_AUDIT_RUN:\s*run_id=([1-9][0-9]*)\s+"
    r"comment_id=([1-9][0-9]*)\s+body_sha256=([0-9a-f]{64})\s*-->"
)
_PUBLICATION_WORKFLOW_LINE_RE = re.compile(
    r"Publication workflow:\s*`"
    + re.escape(audit_publication.WORKFLOW)
    + r"`\s*at\s*`([0-9a-f]{40})`"
)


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

    limits = ((lines, policy.max_pr_lines, "LOC", "max_pr_lines"), (files, policy.max_pr_files, "files", "max_pr_files"))
    if all(limit is None or (count is not None and count <= limit) for count, limit, _, _ in limits):
        return None
    if not snapshot.owner_changes_requested and not snapshot.invalid_gate_override_reason:
        override_label = snapshot.gate_override_label.strip().lower()
        if snapshot.owner_approved and override_label and any(lbl.strip().lower() == override_label for lbl in snapshot.labels):
            return None
        owners = policy_parity.merge_decision_authorities(policy.owner_logins, snapshot.owner_logins)
        if policy_parity.has_exact_head_pr_size_waiver(
            snapshot.comments, authorities=policy_parity.effective_decision_authorities(snapshot, owners=owners),
            owner_authorities=owners, head_sha=snapshot.head_sha, pr_author=snapshot.author, base_ref=snapshot.base_ref,
            base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at,
            allow_solo_owner_self=_has_recognized_agent_builder_provenance(snapshot.labels), repo_owner=repo_owner,
            allow_solo_org=_allow_solo_org(policy, repo_owner_type=snapshot.repo_owner_type),
        ):
            return None
    for count, limit, unit, key in limits:
        if limit is not None and count is not None and count > limit:
            description = f"PR size {count} {unit} exceeds {key}={limit} — split PR or request owner exception"
            return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "failure", description[:140], reasons=("pr_size_exceeded",))
    description = f"Policy evidence unavailable: PR size metadata missing for {snapshot.head_sha[:7]}."
    return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "pending", description[:140], reasons=("pr_size_metadata_unavailable",))


def extract_exact_head_audit_verdicts(
    snapshot: PullRequestSnapshot,
    *,
    trusted_audit_authors: frozenset[str] = DEFAULT_TRUSTED_AUDIT_AUTHORS,
    trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
    attested_comment_ids: set[int] | None = None,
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

    eff_owners = policy_parity.merge_decision_authorities(snapshot.repo_policy.owner_logins if snapshot.repo_policy is not None else (), snapshot.owner_logins)
    eff_auth = policy_parity.effective_decision_authorities(snapshot, owners=eff_owners)
    repo_owner = snapshot.repo.split("/", 1)[0].lower() if "/" in snapshot.repo else ""
    decision_records, _ = policy_parity.collect_trusted_decisions(snapshot.comments, authorities=eff_auth, owner_authorities=eff_owners, head_sha=target_sha, pr_author=snapshot.author, base_ref=snapshot.base_ref, base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at, allow_solo_owner_self=_has_recognized_agent_builder_provenance(snapshot.labels), repo_owner=repo_owner, allow_solo_org=_allow_solo_org(snapshot.repo_policy, repo_owner_type=snapshot.repo_owner_type))
    blk_sevs = policy_parity.effective_snapshot_blocker_severities(snapshot, _snapshot_changed_paths(snapshot))

    # 2. Authenticated exact-HEAD check runs (latest per lane by execution recency:
    #    started_at/id, NOT completed_at first so an in-progress/queued rerun overrides
    #    a stale completed run).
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

    # 3. Attested canonical CODE_MOWER_AUDIT_PUBLICATION comments bound to exact HEAD.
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
        if attested_comment_ids is not None:
            attested_comment_ids.add(comment_id)
        raw_lane = str(marker.get("lane") or "")
        lane = _normalize_audit_product_lane(raw_lane)
        verdict_val = str(marker.get("verdict") or "").strip().upper()
        if not lane or verdict_val not in {"PASS", "BLOCKED"}:
            continue
        created_at = marker.get("created_at") if type(marker.get("created_at")) is int else 0
        sort_key = (created_at, comment_id, index)
        waived = verdict_val == "BLOCKED" and policy_parity.is_blocked_publication_waived(comment, marker, lane=raw_lane, decision_records=decision_records, latest_base_change_at=snapshot.latest_base_change_at, blocker_severities=blk_sevs)
        mapped = "pass" if (verdict_val == "PASS" or waived) else "blocked"
        prev = latest_comment_by_lane.get(lane)
        if prev is None or sort_key >= prev[0]:
            latest_comment_by_lane[lane] = (sort_key, mapped)
    for lane, (_key, mapped) in latest_comment_by_lane.items():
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
