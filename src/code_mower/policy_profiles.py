"""Configurable blocker policy profiles (`solo`, `team`, `regulated`) (#1176)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

VALID_SEVERITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")
DEFAULT_POLICY_PROFILE = "team"
POLICY_PROFILE_NAMES: tuple[str, ...] = ("solo", "team", "regulated")
_VALID_PROFILES_TEXT = ", ".join(POLICY_PROFILE_NAMES)


def _normalize_severity(severity: Any) -> str:
    if not isinstance(severity, str):
        raise ValueError(f"finding severity must be a string; expected one of {', '.join(VALID_SEVERITIES)}")
    normalized = severity.strip().upper()
    if normalized not in VALID_SEVERITIES:
        raise ValueError(f"unsupported finding severity {severity!r}; expected one of {', '.join(VALID_SEVERITIES)}")
    return normalized


@dataclass(frozen=True)
class PolicyProfile:
    """Fail-closed blocker severity profile and declared merge-bar targets.

    Local preflight enforces severity gating (`default_fail_on`). Declared
    merge-bar targets (`require_independent_peers`, `require_audit_evidence`)
    are advisory profile metadata not yet automatically enforced by the
    generated CI merge gate; configure required merge-authority lanes
    explicitly in `code-mower.yml`.
    """

    name: str
    blocking_severities: tuple[str, ...]
    advisory_severities: tuple[str, ...]
    default_fail_on: str
    require_independent_peers: int
    require_audit_evidence: bool = False
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip() or self.name != self.name.strip().lower():
            raise ValueError("policy profile name must be a canonical non-empty lowercase string")
        for field_name in ("blocking_severities", "advisory_severities"):
            val = getattr(self, field_name)
            if (
                not isinstance(val, tuple)
                or not all(type(item) is str and item in VALID_SEVERITIES for item in val)
                or len(set(val)) != len(val)
            ):
                raise ValueError(f"{field_name} must be a tuple of unique severities from {VALID_SEVERITIES}")
        if not self.blocking_severities:
            raise ValueError("blocking_severities must not be empty")
        blocking_set, advisory_set = set(self.blocking_severities), set(self.advisory_severities)
        if not blocking_set.isdisjoint(advisory_set):
            raise ValueError("blocking_severities and advisory_severities must be disjoint")
        if blocking_set | advisory_set != set(VALID_SEVERITIES):
            raise ValueError(f"blocking_severities and advisory_severities must partition {VALID_SEVERITIES}")
        if type(self.default_fail_on) is not str or self.default_fail_on not in blocking_set:
            raise ValueError("default_fail_on must be one of blocking_severities")
        if type(self.require_independent_peers) is not int or self.require_independent_peers < 1:
            raise ValueError("require_independent_peers must be a positive integer")
        if type(self.require_audit_evidence) is not bool:
            raise ValueError("require_audit_evidence must be a boolean")
        if not isinstance(self.description, str):
            raise ValueError("description must be a string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "blocking_severities": list(self.blocking_severities),
            "advisory_severities": list(self.advisory_severities),
            "default_fail_on": self.default_fail_on,
            "require_independent_peers": self.require_independent_peers,
            "require_audit_evidence": self.require_audit_evidence,
            "description": self.description,
        }

    def is_blocking_severity(self, severity: str) -> bool:
        """Return True iff `severity` is blocking under this profile (fails closed on invalid input)."""
        return _normalize_severity(severity) in self.blocking_severities

    def evaluate_findings(self, findings: Iterable[Any]) -> tuple[bool, tuple[Any, ...]]:
        """Evaluate findings against this profile, returning `(passed, blocking_findings)`."""
        if isinstance(findings, (str, bytes, bytearray, Mapping)) or not isinstance(findings, Iterable):
            raise TypeError("findings must be an iterable of finding mappings or objects")
        blocking: list[Any] = []
        for index, item in enumerate(findings):
            if isinstance(item, Mapping):
                if "severity" not in item:
                    raise ValueError(f"finding at index {index} is missing required 'severity' field")
                severity = item["severity"]
            elif hasattr(item, "severity"):
                severity = item.severity
            else:
                raise TypeError(f"finding at index {index} must be a mapping or object with a 'severity' attribute")
            if self.is_blocking_severity(severity):
                blocking.append(item)
        return (not blocking, tuple(blocking))


POLICY_PROFILES: Mapping[str, PolicyProfile] = MappingProxyType(
    {
        "solo": PolicyProfile(
            name="solo", blocking_severities=("P0", "P1"), advisory_severities=("P2", "P3"),
            default_fail_on="P1", require_independent_peers=1, require_audit_evidence=False,
            description="Fast solo iteration: P0/P1 block; P2/P3 advisory.",
        ),
        "team": PolicyProfile(
            name="team", blocking_severities=("P0", "P1", "P2"), advisory_severities=("P3",),
            default_fail_on="P2", require_independent_peers=2, require_audit_evidence=False,
            description="Default team bar: P0/P1/P2 block; P3 advisory.",
        ),
        "regulated": PolicyProfile(
            name="regulated", blocking_severities=("P0", "P1", "P2"), advisory_severities=("P3",),
            default_fail_on="P2", require_independent_peers=2, require_audit_evidence=True,
            description="Strict regulated bar: P0/P1/P2 block with mandatory dual-peer evidence.",
        ),
    }
)


def resolve_policy_profile(name: str | None = None, *, default: str = DEFAULT_POLICY_PROFILE) -> PolicyProfile:
    """Resolve a canonical policy profile by case-insensitive name (failing closed on invalid input)."""
    if not isinstance(default, str):
        raise ValueError(f"default policy profile must be a string; valid profiles: {_VALID_PROFILES_TEXT}")
    default_key = default.strip().lower()
    if default_key not in POLICY_PROFILES:
        raise ValueError(f"unknown default policy profile {default!r}; valid profiles: {_VALID_PROFILES_TEXT}")
    if name is None:
        return POLICY_PROFILES[default_key]
    if not isinstance(name, str):
        raise ValueError(f"policy profile must be a string; valid profiles: {_VALID_PROFILES_TEXT}")
    key = name.strip().lower()
    if key not in POLICY_PROFILES:
        raise ValueError(f"unknown policy profile {name!r}; valid profiles: {_VALID_PROFILES_TEXT}")
    return POLICY_PROFILES[key]


def policy_profile_from_config(config: Mapping[str, Any]) -> PolicyProfile:
    """Resolve `audit.policy_profile` from a Code Mower config mapping (defaulting to `team`)."""
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    raw_audit = config.get("audit")
    if raw_audit is None:
        return resolve_policy_profile(None)
    if not isinstance(raw_audit, Mapping):
        raise ValueError("audit must be a mapping")
    if "policy_profile" not in raw_audit:
        return resolve_policy_profile(None)
    raw_profile = raw_audit["policy_profile"]
    if not isinstance(raw_profile, str):
        raise ValueError(f"audit.policy_profile must be a string; valid profiles: {_VALID_PROFILES_TEXT}")
    return resolve_policy_profile(raw_profile)
