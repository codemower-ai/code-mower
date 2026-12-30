"""Least-privilege GitHub App permission profiles and ADR #1146 invariants.

This module defines the two supported v1.7 GitHub App postures:

- ``shadow``: strictly read-only metadata observation (zero remote mutations,
  no ``contents`` permission).
- ``active``: adds only narrow idempotent ``post_bounded_status`` publication
  (``statuses: write``, optional ``checks: write`` for future check-run
  compatibility), with no ``contents`` permission and no merge authority.

All profiles honor ``docs/operator-contract-v1.md`` (#1101) and ADR #1146
(``docs/adr-1096-operator-rescope.md``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any


GATE_STATUS_CONTEXT = "code-mower/gate"
GATE_SHADOW_STATUS_CONTEXT = "code-mower/gate-shadow"
ALLOWED_GATE_STATUS_CONTEXTS: frozenset[str] = frozenset(
    {GATE_STATUS_CONTEXT, GATE_SHADOW_STATUS_CONTEXT}
)
REPO_PUBLISH_MODES: frozenset[str] = frozenset({"shadow", "active"})
_REPO_SEGMENT_RE = re.compile(r"\A[A-Za-z0-9._-]+\Z")
_REPO_SLUG_RE = re.compile(r"\A[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")


def _parse_repo_entry(entry: object, *, allow_wildcard: bool) -> tuple[str, str] | None:
    if not isinstance(entry, str):
        return None
    owner, sep, name = entry.strip().lower().partition("/")
    if not sep or "/" in name:
        return None
    if not owner or owner in {".", ".."} or ".." in owner or _REPO_SEGMENT_RE.fullmatch(owner) is None:
        return None
    if name == "*":
        return (owner, "*") if allow_wildcard else None
    if not name or name in {".", ".."} or ".." in name or _REPO_SEGMENT_RE.fullmatch(name) is None:
        return None
    return (owner, name)


def is_valid_repo_slug(repo: object) -> bool:
    """Return True iff ``repo`` is a valid concrete ``owner/repo`` slug."""
    return _parse_repo_entry(repo, allow_wildcard=False) is not None


def is_owner_wildcard(entry: object) -> bool:
    """Return True iff ``entry`` is a valid ``owner/*`` wildcard allowlist pattern."""
    parsed = _parse_repo_entry(entry, allow_wildcard=True)
    return parsed is not None and parsed[1] == "*"


def is_valid_repo_allowlist_entry(entry: object) -> bool:
    """Return True iff ``entry`` is a concrete ``owner/repo`` slug or ``owner/*`` wildcard."""
    return _parse_repo_entry(entry, allow_wildcard=True) is not None


def owner_wildcard_for(repo: str) -> str:
    """Return the normalized ``owner/*`` wildcard pattern for a concrete ``owner/repo`` slug."""
    return f"{repo.strip().lower().split('/', 1)[0]}/*"


def lookup_repo_mapping(mapping: Mapping[str, Any], repo: str, default: Any = None) -> Any:
    """Look up ``repo`` in ``mapping`` with exact ``owner/repo`` overriding ``owner/*``."""
    slug = repo.strip().lower()
    if slug in mapping:
        return mapping[slug]
    wildcard = owner_wildcard_for(slug)
    return mapping[wildcard] if wildcard in mapping else default

# Bounded Code Mower PR housekeeping mutations gated by the ADR-1096 v2 opt-in addendum.
_PR_OPS = (
    "add_managed_label", "remove_managed_label", "post_p2_checkin_comment",
    "assign_owner", "post_owner_notify_comment", "post_fix_round_comment", "publish_audit_check_run",
    "create_p2_followup_issue", "post_p2_graduation_comment",
    "post_steward_ci_comment",
)
PR_OPS_MUTATIONS: frozenset[str] = frozenset(_PR_OPS)
MANAGED_PR_OPS_LABEL_PATTERNS: tuple[str, ...] = (
    "builder:*", "needs-*-audit", "*-audit-done", "*-audit-blocked", "needs-owner", "owner-decision",
)
_MANAGED_LABEL_TOKEN = r"[a-z0-9]+(?:[-_][a-z0-9]+)*"
_MANAGED_LABEL_RE = re.compile(
    rf"\A(?:builder:{_MANAGED_LABEL_TOKEN}|needs-{_MANAGED_LABEL_TOKEN}-audit"
    rf"|{_MANAGED_LABEL_TOKEN}-audit-(?:done|blocked)|needs-owner|owner-decision)\Z",
    re.IGNORECASE,
)
MAX_MANAGED_LABEL_CHARS = 64

# Operations unconditionally denied by docs/operator-contract-v1.md (#1101).
DENIED_OPERATIONS: frozenset[str] = frozenset(
    {
        "merge_pull_request",
        "approve_own_work",
        "weaken_branch_protection",
        "expose_private_content",
        "expand_repository_allowlist",
        "mint_or_rotate_credentials",
    }
)

# GitHub App permissions forbidden in BOTH shadow and active v1.7 profiles.
# Omitting ``contents`` blocks tree/blob reads, clones, archives, pushes, and merges.
FORBIDDEN_PERMISSIONS: frozenset[str] = frozenset(
    {
        "contents",
        "administration",
        "workflows",
        "secrets",
        "deployments",
        "environments",
        "packages",
        "pages",
        "repository_hooks",
        "single_file",
        "members",
        "organization_administration",
        "organization_hooks",
        "organization_secrets",
        "organization_projects",
    }
)

# Explicit versioned Wave 1A contract addendum per ADR #1146 Section 2.1.
# Scoped SOLELY to idempotent ``post_bounded_status`` publication keyed on
# (repo_id, pr_number, head_sha); all other #1101 invariants remain intact.
DB_FREE_POST_BOUNDED_STATUS_ADDENDUM: Mapping[str, Any] = MappingProxyType(
    {
        "schema": "code_mower.operatorAddendum.v1",
        "addendum_version": "1.14-db-free-post-bounded-status",
        "parent_contract": "code_mower.operatorPolicy.v1",
        "adr_reference": "docs/adr-1096-operator-rescope.md",
        "exempted_mutations": ("post_bounded_status",),
        "allowed_status_contexts": (GATE_STATUS_CONTEXT, GATE_SHADOW_STATUS_CONTEXT),
        "idempotency_key_fields": ("repo_id", "pr_number", "head_sha", "context"),
        "skip_unchanged_status": True,
        "contents_permission": "none",
        "client_boundary_patch_stripping": True,
        "operator_merge": False,
        "merge_approval": "human_required",
    }
)

# Explicit opt-in ADR-1096 v2 bounded `issues: write` + `pull_requests: write` addendum (Ref #1159, #1384).
# Frozen v1 defaults (`shadow`, `active`) remain unchanged unless owner opts in.
DB_FREE_PR_OPS_ADDENDUM: Mapping[str, Any] = MappingProxyType({
    "schema": "code_mower.operatorAddendum.v2", "addendum_version": "1.15-db-free-pr-ops", "status": "opt_in_addendum",
    "default_profiles_unchanged": ("shadow", "active"), "parent_contract": "code_mower.operatorPolicy.v1",
    "adr_reference": "docs/adr-1096-operator-rescope.md", "profile": "active_pr_ops", "opt_in_required": True,
    "exempted_mutations": ("post_bounded_status", *_PR_OPS),
    "allowed_status_contexts": (GATE_STATUS_CONTEXT, GATE_SHADOW_STATUS_CONTEXT),
    "managed_label_patterns": MANAGED_PR_OPS_LABEL_PATTERNS, "forbidden_labels": ("gate:override",),
    "issues_permission": "write", "pull_requests_permission": "write",
    "contents_permission": "none", "workflows_permission": "none",
    "administration_permission": "none", "client_boundary_patch_stripping": True, "operator_merge": False, "merge_approval": "human_required",
})

_LEVEL_RANK: Mapping[str, int] = MappingProxyType(
    {
        "none": 0,
        "read": 1,
        "write": 2,
        "admin": 3,
    }
)


class PermissionProfileError(ValueError):
    """Raised when a profile name, permission grant, or mutation violates policy."""


def is_managed_pr_ops_label(label: object) -> bool:
    """Return True iff ``label`` matches the strict Cloud Gate managed-label allowlist."""
    return isinstance(label, str) and bool(label) and len(label) <= MAX_MANAGED_LABEL_CHARS and label.isascii() and label == label.strip() and label.lower() != "gate:override" and _MANAGED_LABEL_RE.fullmatch(label) is not None


def assert_managed_pr_ops_label(label: object) -> str:
    """Fail closed unless ``label`` is strictly within the managed-label allowlist."""
    if not is_managed_pr_ops_label(label):
        raise PermissionProfileError(f"label {label!r} is outside the Cloud Gate managed-label allowlist")
    return str(label)


@dataclass(frozen=True)
class PermissionProfile:
    """Closed least-privilege permission posture for the GitHub App service."""

    name: str
    mutations_enabled: bool
    required_permissions: Mapping[str, str]
    optional_permissions: Mapping[str, str]
    allowed_mutations: frozenset[str]
    allows_merge: bool = False
    description: str = ""

    def __post_init__(self) -> None:
        if self.allows_merge:
            raise PermissionProfileError("GitHub App profile must never allow merge authority")
        if "contents" in self.required_permissions or "contents" in self.optional_permissions:
            raise PermissionProfileError(
                "GitHub App profile must never request 'contents' permission"
            )
        forbidden_declared = (set(self.required_permissions) | set(self.optional_permissions)) & FORBIDDEN_PERMISSIONS
        if forbidden_declared:
            raise PermissionProfileError(f"GitHub App profile declared forbidden permissions: {sorted(forbidden_declared)}")
        if not self.mutations_enabled and self.allowed_mutations:
            raise PermissionProfileError("read-only profile cannot allow remote mutations")
        forbidden_mutations = self.allowed_mutations & DENIED_OPERATIONS
        if forbidden_mutations:
            raise PermissionProfileError(
                f"profile attempted to allow denied operations: {sorted(forbidden_mutations)}"
            )
        if (self.allowed_mutations & PR_OPS_MUTATIONS) and (
            self.required_permissions.get("issues") != "write"
            or self.required_permissions.get("pull_requests") != "write"
        ):
            raise PermissionProfileError(
                "PR ops mutations require explicit 'issues: write' and 'pull_requests: write' permissions"
            )
        if "publish_audit_check_run" in self.allowed_mutations and not any(
            permissions.get("checks") == "write" for permissions in (self.required_permissions, self.optional_permissions)
        ):
            raise PermissionProfileError("audit check runs require 'checks: write' permission")

    @property
    def allows_pr_ops(self) -> bool:
        return self.mutations_enabled and bool(self.allowed_mutations & PR_OPS_MUTATIONS)

    def token_request_permissions(
        self,
        *,
        allow_checks_write: bool = False,
        allow_actions_read: bool = False,
        allow_contents_read: bool = False,
    ) -> dict[str, str]:
        """Return the downscoped permission payload for installation token exchange."""

        requested = dict(self.required_permissions)
        if allow_checks_write and "checks" in self.optional_permissions:
            requested["checks"] = self.optional_permissions["checks"]
        if allow_actions_read and "actions" in self.optional_permissions:
            requested["actions"] = self.optional_permissions["actions"]
        if allow_contents_read:
            if not self.allows_pr_ops:
                raise PermissionProfileError(
                    f"profile {self.name!r} does not allow opt-in 'contents: read' policy auto-read; "
                    "requires 'active_pr_ops'"
                )
            requested["contents"] = "read"
        return requested

    def assert_mutation_allowed(self, operation: str) -> None:
        """Fail closed unless ``operation`` is explicitly permitted by this profile."""

        normalized = str(operation or "").strip()
        if not normalized:
            raise PermissionProfileError("mutation operation must be non-empty")
        if normalized in DENIED_OPERATIONS:
            raise PermissionProfileError(
                f"operation {normalized!r} is unconditionally denied by Operator contract v1"
            )
        if not self.mutations_enabled:
            raise PermissionProfileError(
                f"profile {self.name!r} is read-only; mutation {normalized!r} is denied"
            )
        if normalized not in self.allowed_mutations:
            raise PermissionProfileError(
                f"mutation {normalized!r} is not authorized in profile {self.name!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "mutations_enabled": self.mutations_enabled,
            "required_permissions": dict(self.required_permissions),
            "optional_permissions": dict(self.optional_permissions),
            "allowed_mutations": sorted(self.allowed_mutations),
            "allows_merge": self.allows_merge,
            "forbidden_permissions": sorted(FORBIDDEN_PERMISSIONS),
            "denied_operations": sorted(DENIED_OPERATIONS),
            "description": self.description,
        }


PROFILE_SHADOW = PermissionProfile(
    name="shadow",
    mutations_enabled=False,
    required_permissions=MappingProxyType(
        {
            "metadata": "read",
            "pull_requests": "read",
            "issues": "read",
            "checks": "read",
            "statuses": "read",
        }
    ),
    optional_permissions=MappingProxyType(
        {
            "actions": "read",
        }
    ),
    allowed_mutations=frozenset(),
    allows_merge=False,
    description=(
        "Strictly read-only metadata observation. Never requests contents access and "
        "never publishes commit statuses or merges pull requests."
    ),
)

PROFILE_ACTIVE = PermissionProfile(
    name="active",
    mutations_enabled=True,
    required_permissions=MappingProxyType(
        {
            "metadata": "read",
            "pull_requests": "read",
            "issues": "read",
            "checks": "read",
            "statuses": "write",
        }
    ),
    optional_permissions=MappingProxyType(
        {
            "checks": "write",
            "actions": "read",
        }
    ),
    allowed_mutations=frozenset({"post_bounded_status"}),
    allows_merge=False,
    description=(
        "Narrow bounded status publication (code-mower/gate or optional code-mower/gate-shadow "
        "commit status via post_bounded_status under ADR #1146 addendum). Never requests contents "
        "access and never holds merge authority."
    ),
)

PROFILE_ACTIVE_PR_OPS = PermissionProfile(
    name="active_pr_ops", mutations_enabled=True,
    required_permissions=MappingProxyType({"metadata": "read", "pull_requests": "write", "issues": "write", "checks": "read", "statuses": "write"}),
    optional_permissions=MappingProxyType({"checks": "write", "actions": "read"}),
    allowed_mutations=frozenset({"post_bounded_status", *PR_OPS_MUTATIONS}), allows_merge=False,
    description="Opt-in ADR-1096 v2 profile adding bounded PR label/housekeeping operations (issues: write, pull_requests: write, managed-label allowlist only) without contents, workflows, administration, or merge authority.",
)

PROFILES: Mapping[str, PermissionProfile] = MappingProxyType(
    {
        "shadow": PROFILE_SHADOW,
        "active": PROFILE_ACTIVE,
        "active_pr_ops": PROFILE_ACTIVE_PR_OPS,
    }
)


def get_profile(name: str) -> PermissionProfile:
    """Resolve a named permission profile, failing closed on unknown values."""

    normalized = str(name or "").strip().lower()
    if normalized not in PROFILES:
        valid = ", ".join(sorted(PROFILES))
        raise PermissionProfileError(
            f"unknown GitHub App profile {name!r}; expected one of: {valid}"
        )
    return PROFILES[normalized]


def validate_shadow_status_context(context: str | None) -> str | None:
    cleaned = str(context or "").strip()
    if not cleaned:
        return None
    if cleaned not in ALLOWED_GATE_STATUS_CONTEXTS or cleaned == GATE_STATUS_CONTEXT:
        raise PermissionProfileError(f"shadow status context must be {GATE_SHADOW_STATUS_CONTEXT!r}, got {context!r}")
    return cleaned


def parse_repo_allowlist_modes(
    raw_allowlist: str, *, profile: PermissionProfile,
    active_repos_csv: str | None = None, shadow_context: str | None = None,
) -> tuple[tuple[str, ...], dict[str, str], str | None]:
    """Parse ``owner/repo[:shadow|:active]`` or ``owner/*[:shadow|:active]`` allowlist and active opt-in."""
    validated_shadow_ctx = validate_shadow_status_context(shadow_context)
    ordered_repos: list[str] = []
    explicit_modes: dict[str, str | None] = {}
    has_explicit_modes = False
    for raw_item in str(raw_allowlist or "").split(","):
        item = raw_item.strip()
        if not item:
            continue
        if ":" in item:
            parts = item.split(":")
            if len(parts) != 2 or parts[1].strip().lower() not in REPO_PUBLISH_MODES:
                raise PermissionProfileError(f"invalid repository mode entry: {item!r}")
            slug, mode, has_explicit_modes = parts[0].strip().lower(), parts[1].strip().lower(), True
        else:
            slug, mode = item.lower(), None
        if not is_valid_repo_allowlist_entry(slug):
            raise PermissionProfileError(f"invalid repository slug: {raw_item.strip()!r}")
        if slug in explicit_modes:
            prev = explicit_modes[slug]
            if prev is not None and mode is not None and prev != mode:
                raise PermissionProfileError(f"conflicting publish modes for {slug!r}")
            explicit_modes[slug] = prev or mode
        else:
            ordered_repos.append(slug)
            explicit_modes[slug] = mode
    active_set: set[str] = set()
    for raw_active in str(active_repos_csv or "").split(","):
        active_slug = raw_active.strip().lower()
        if not active_slug:
            continue
        in_allowlist = is_valid_repo_allowlist_entry(active_slug) and (
            active_slug in explicit_modes
            or (not is_owner_wildcard(active_slug) and owner_wildcard_for(active_slug) in explicit_modes)
        )
        if not in_allowlist:
            raise PermissionProfileError(f"active repository {active_slug!r} is invalid or outside allowlist")
        if explicit_modes.get(active_slug) == "shadow":
            raise PermissionProfileError(f"repository {active_slug!r} conflicts (:shadow vs active)")
        active_set.add(active_slug)
    default_mode = "shadow" if (has_explicit_modes or active_repos_csv is not None) else ("active" if profile.mutations_enabled else "shadow")
    repo_modes = {s: ("active" if s in active_set else (explicit_modes[s] or default_mode)) for s in ordered_repos}
    for active_slug in sorted(active_set):
        if active_slug not in repo_modes:
            repo_modes[active_slug] = "active"
    if not profile.mutations_enabled and (validated_shadow_ctx is not None or any(m == "active" for m in repo_modes.values())):
        raise PermissionProfileError("active per-repo mode or shadow publish context requires profile 'active'")
    if validated_shadow_ctx is not None and ordered_repos and not any(m == "shadow" for m in repo_modes.values()):
        raise PermissionProfileError("shadow publish context requires explicit per-repo shadow mode (set CODE_MOWER_GITHUB_APP_ACTIVE_REPOS or :shadow)")
    return tuple(ordered_repos), repo_modes, validated_shadow_ctx


@dataclass(frozen=True)
class PermissionValidationResult:
    """Outcome of checking granted installation permissions against a profile."""

    valid: bool
    profile: str
    granted_permissions: Mapping[str, str]
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "profile": self.profile,
            "granted_permissions": dict(sorted(self.granted_permissions.items())),
            "errors": list(self.errors),
        }


def validate_granted_permissions(
    profile: PermissionProfile,
    granted_permissions: Mapping[str, Any] | None,
    *,
    allow_checks_write: bool = False,
    allow_actions_read: bool = False,
    allow_contents_read: bool = False,
) -> PermissionValidationResult:
    """Validate installation token permissions against the least-privilege profile.

    Fails closed when:
    - Any forbidden permission (especially ``contents``) is granted.
    - Any required permission is missing or below the required level.
    - Any permission exceeds the maximum level permitted by the profile (for
      example ``statuses: write`` in ``shadow`` or ``pull_requests: write`` in
      ``shadow`` or ``active``).
    """

    if not isinstance(granted_permissions, Mapping):
        return PermissionValidationResult(
            valid=False,
            profile=profile.name,
            granted_permissions={},
            errors=("installation token response did not include a permissions mapping",),
        )

    normalized_grants: dict[str, str] = {}
    errors: list[str] = []

    for raw_key, raw_level in granted_permissions.items():
        key = str(raw_key).strip().lower()
        level = str(raw_level).strip().lower()
        if not key:
            errors.append("granted permissions contained an empty permission name")
            continue
        if level not in _LEVEL_RANK:
            errors.append(f"permission {key!r} has unknown access level {raw_level!r}")
            continue
        normalized_grants[key] = level

    allowed_max: dict[str, str] = dict(profile.required_permissions)
    if allow_checks_write and "checks" in profile.optional_permissions:
        allowed_max["checks"] = profile.optional_permissions["checks"]
    if allow_actions_read and "actions" in profile.optional_permissions:
        allowed_max["actions"] = profile.optional_permissions["actions"]
    allow_bounded_contents = bool(allow_contents_read) and profile.allows_pr_ops
    if allow_bounded_contents:
        allowed_max["contents"] = "read"

    # 1. Reject forbidden permissions (including contents unless explicitly opted in on active_pr_ops).
    for key, level in sorted(normalized_grants.items()):
        if level == "none":
            continue
        if key in FORBIDDEN_PERMISSIONS and not (allow_bounded_contents and key == "contents"):
            errors.append(
                f"forbidden permission {key}:{level} is granted; remove {key!r} from GitHub App"
            )
            continue
        if key not in allowed_max:
            errors.append(
                f"unexpected permission {key}:{level} exceeds {profile.name!r} least-privilege profile"
            )
            continue
        if _LEVEL_RANK[level] > _LEVEL_RANK[allowed_max[key]]:
            errors.append(
                f"permission {key}:{level} exceeds maximum allowed "
                f"{key}:{allowed_max[key]} for profile {profile.name!r}"
            )

    # 2. Ensure all required permissions are present at the required level.
    for key, required_level in sorted(profile.required_permissions.items()):
        granted_level = normalized_grants.get(key, "none")
        if _LEVEL_RANK.get(granted_level, 0) < _LEVEL_RANK[required_level]:
            errors.append(
                f"missing required permission {key}:{required_level} "
                f"(granted: {granted_level})"
            )

    return PermissionValidationResult(
        valid=not errors,
        profile=profile.name,
        granted_permissions=MappingProxyType(normalized_grants),
        errors=tuple(errors),
    )
