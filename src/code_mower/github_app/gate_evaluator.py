"""Pure check classification, builder identity, and lane normalization helpers.

First extracted slice of GitHub App gate evaluation logic from
``code_mower.github_app.reconciler``. All helpers here are pure and free of
GitHub API/network calls or ``reconciler`` imports so subsequent evaluator
slices can build cleanly on top without circular dependencies.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .. import audit_publication, vendor_families
from ..participants import ALIASES as PARTICIPANT_ALIASES
from ..provider_registry import REFERENCE_PROVIDERS
from . import pr_ops_parity
from .gate_events import sanitize_builder_vendor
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
