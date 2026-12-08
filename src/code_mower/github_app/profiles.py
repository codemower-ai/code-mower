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

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any


GATE_STATUS_CONTEXT = "code-mower/gate"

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
        "addendum_version": "1.7-db-free-post-bounded-status",
        "parent_contract": "code_mower.operatorPolicy.v1",
        "adr_reference": "docs/adr-1096-operator-rescope.md",
        "exempted_mutations": ("post_bounded_status",),
        "idempotency_key_fields": ("repo_id", "pr_number", "head_sha", "context"),
        "skip_unchanged_status": True,
        "contents_permission": "none",
        "client_boundary_patch_stripping": True,
        "operator_merge": False,
        "merge_approval": "human_required",
    }
)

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
        if not self.mutations_enabled and self.allowed_mutations:
            raise PermissionProfileError("read-only profile cannot allow remote mutations")
        forbidden_mutations = self.allowed_mutations & DENIED_OPERATIONS
        if forbidden_mutations:
            raise PermissionProfileError(
                f"profile attempted to allow denied operations: {sorted(forbidden_mutations)}"
            )

    def token_request_permissions(
        self,
        *,
        allow_checks_write: bool = False,
        allow_actions_read: bool = False,
    ) -> dict[str, str]:
        """Return the downscoped permission payload for installation token exchange."""

        requested = dict(self.required_permissions)
        if allow_checks_write and "checks" in self.optional_permissions:
            requested["checks"] = self.optional_permissions["checks"]
        if allow_actions_read and "actions" in self.optional_permissions:
            requested["actions"] = self.optional_permissions["actions"]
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
        "Narrow bounded status publication (code-mower/gate commit status via "
        "post_bounded_status under ADR #1146 addendum). Never requests contents "
        "access and never holds merge authority."
    ),
)

PROFILES: Mapping[str, PermissionProfile] = MappingProxyType(
    {
        "shadow": PROFILE_SHADOW,
        "active": PROFILE_ACTIVE,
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
) -> PermissionValidationResult:
    """Validate installation token permissions against the least-privilege profile.

    Fails closed when:
    - Any forbidden permission (especially ``contents``) is granted.
    - Any required permission is missing or below the required level.
    - Any permission exceeds the maximum level permitted by the profile (for
      example ``statuses: write`` in ``shadow`` or ``pull_requests: write`` in
      either profile).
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

    # 1. Reject forbidden permissions (including contents: read or contents: write).
    for key, level in sorted(normalized_grants.items()):
        if level == "none":
            continue
        if key in FORBIDDEN_PERMISSIONS:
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
