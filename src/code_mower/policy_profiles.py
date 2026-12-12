"""Configurable blocker policy profiles (`solo`, `team`, `regulated`) (#1176)."""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

VALID_SEVERITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")
DEFAULT_POLICY_PROFILE = "team"
POLICY_PROFILE_NAMES: tuple[str, ...] = ("solo", "team", "regulated")
POLICY_PROFILE_STRICTNESS: Mapping[str, int] = MappingProxyType({"solo": 0, "team": 1, "regulated": 2})
DEFAULT_CRITICAL_REGULATED_PREFIXES: tuple[str, ...] = (
    ".github/workflows/", "src/code_mower/builder_lineage", "src/code_mower/operator_store",
    "src/code_mower/policy_profiles", "src/code_mower/config.py", "migrations/", "auth/", "security/",
)
DEFAULT_CRITICAL_REGULATED_PATH_PROFILES: Mapping[str, str] = MappingProxyType(
    {prefix: "regulated" for prefix in DEFAULT_CRITICAL_REGULATED_PREFIXES}
)
_VALID_PROFILES_TEXT = ", ".join(POLICY_PROFILE_NAMES)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_GLOB_CHARS = frozenset("*?[]")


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


@dataclass(frozen=True)
class PathProfileResolution:
    """Deterministic result of path-aware policy profile resolution."""

    profile: PolicyProfile
    default_profile: PolicyProfile
    matched_rules: tuple[tuple[str, str, str], ...] = ()
    failed_closed: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile.name, "default_profile": self.default_profile.name,
            "matched_rules": [{"path": p, "pattern": pat, "profile": prof} for p, pat, prof in self.matched_rules],
            "failed_closed": self.failed_closed, "reason": self.reason,
        }


def _strictest_profile(*profiles: PolicyProfile) -> PolicyProfile:
    return max(profiles, key=lambda prof: POLICY_PROFILE_STRICTNESS[prof.name])


def _validate_path_pattern(pattern: Any) -> str:
    if (
        not isinstance(pattern, str) or not pattern or pattern != pattern.strip()
        or _CONTROL_CHARS_RE.search(pattern) or "\\" in pattern or pattern.startswith("/")
        or "//" in pattern or any(ch in _GLOB_CHARS for ch in pattern)
    ):
        raise ValueError(f"invalid path profile pattern {pattern!r}: must be a safe relative POSIX path")
    body = pattern[:-1] if pattern.endswith("/") else pattern
    if not body or any(seg in {"", ".", ".."} for seg in body.split("/")):
        raise ValueError(f"invalid path profile pattern {pattern!r}: dot or traversal segments are not allowed")
    return pattern


def _normalize_changed_path(raw_path: Any) -> str | None:
    if (
        not isinstance(raw_path, str) or not raw_path or raw_path != raw_path.strip()
        or _CONTROL_CHARS_RE.search(raw_path) or "\\" in raw_path
        or raw_path.startswith("/") or raw_path.endswith("/") or "//" in raw_path
    ):
        return None
    return None if any(seg in {"", ".", ".."} for seg in raw_path.split("/")) else raw_path


def _pattern_matches_path(pattern: str, path: str) -> bool:
    pat_cf, path_cf = pattern.casefold(), path.casefold()
    if pat_cf.endswith("/"):
        return path_cf.startswith(pat_cf) or path_cf == (r := pat_cf.rstrip("/")) or (pat_cf.count("/") == 1 and (f"/{pat_cf}" in path_cf or path_cf.endswith(f"/{r}")))
    if pat_cf.startswith(".") and "/" not in pat_cf:
        return path_cf.rsplit("/", 1)[-1].endswith(pat_cf)
    if "/" not in pat_cf:
        return path_cf == pat_cf or path_cf.rsplit("/", 1)[-1] == pat_cf
    if path_cf == pat_cf or path_cf.startswith(f"{pat_cf}/"):
        return True
    return "." not in pat_cf.rsplit("/", 1)[-1] and any(path_cf.startswith(f"{pat_cf}{sep}") for sep in (".", "_", "-"))


def _validate_rule_entries(entries: Iterable[tuple[Any, Any]], *, reject_conflicts: bool = False) -> tuple[tuple[str, PolicyProfile], ...]:
    validated, seen_cf = [], {}
    for raw_pattern, raw_profile in entries:
        pattern = _validate_path_pattern(raw_pattern)
        if not isinstance(raw_profile, str):
            raise ValueError(f"path profile for {pattern!r} must be a string; valid profiles: {_VALID_PROFILES_TEXT}")
        profile = resolve_policy_profile(raw_profile)
        key_cf = pattern.casefold()
        if reject_conflicts and key_cf in seen_cf and seen_cf[key_cf] != profile.name:
            raise ValueError(f"conflicting path profile rules for pattern {pattern!r}")
        seen_cf[key_cf] = profile.name
        validated.append((pattern, profile))
    return tuple(validated)


def _parse_json_rules(text: str) -> list[tuple[Any, Any]]:
    def _reject_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"duplicate path profile rule key {k!r}")
            out[k] = v
        return out
    try:
        parsed = json.loads(text, object_pairs_hook=_reject_dupes)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in path profile rules: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("JSON path profile rules must be an object mapping pattern to profile")
    return list(parsed.items())


def parse_path_profile_rules(spec: str | Mapping[str, str] | None) -> dict[str, str]:
    """Parse and strictly validate path-to-profile rules from a CLI/env string or mapping."""
    if spec is None:
        return {}
    if isinstance(spec, Mapping):
        entries = list(spec.items())
    elif isinstance(spec, str):
        text = spec.strip()
        if not text:
            raise ValueError("path profile rules must not be empty")
        if text.startswith("{"):
            entries = _parse_json_rules(text)
        else:
            entries = []
            for raw in text.split(","):
                entry = raw.strip()
                if not entry or "=" not in entry:
                    raise ValueError(f"invalid path profile rule {raw!r}; expected pattern=profile")
                pat, prof = entry.split("=", 1)
                entries.append((pat.strip(), prof.strip()))
    else:
        raise TypeError("path profile rules must be a string, mapping, or None")
    return {pat: prof.name for pat, prof in _validate_rule_entries(entries, reject_conflicts=True)}


def format_policy_profile_summary(profile: PolicyProfile) -> str:
    canonical = coerce_optional_policy_profile(profile)
    if canonical is None:
        raise ValueError(f"policy profile must be a canonical PolicyProfile; valid profiles: {_VALID_PROFILES_TEXT}")
    blocking, advisory = "/".join(canonical.blocking_severities), "/".join(canonical.advisory_severities)
    return f"(policy profile: {canonical.name} \u2014 {blocking} block{f'; {advisory} advisory' if advisory else ''})"


def format_comment_policy_note(policy_profile: str | None, *, arrow: str = "->") -> str:
    return format_policy_profile_summary(resolve_policy_profile(policy_profile)) if policy_profile else f"(blocker policy: any P0/P1/P2 {arrow} BLOCKED)"


def parse_live_policy_args(policy_profile: str | None, path_profile_rules: str | Mapping[str, str] | None) -> tuple[str | None, dict[str, str]]:
    return (
        resolve_policy_profile(policy_profile).name if policy_profile is not None else None,
        parse_path_profile_rules(path_profile_rules) if path_profile_rules is not None else {},
    )


def decode_nul_git_paths(raw: bytes) -> tuple[tuple[str, ...], bool]:
    """Decode NUL-delimited Git path bytes; returns `(paths, all_utf8_valid)`."""
    paths: list[str] = []
    all_valid = True
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        try:
            paths.append(entry.decode("utf-8", errors="strict"))
        except UnicodeDecodeError:
            all_valid = False
            paths.append(entry.decode("utf-8", errors="replace"))
    return tuple(paths), all_valid


def resolve_live_audit_profile(
    policy_profile: str | None, path_profile_rules: Mapping[str, str] | None, changed_paths: Sequence[str] | None
) -> PathProfileResolution | None:
    if policy_profile is None and not path_profile_rules:
        return None
    effective_rules = dict(DEFAULT_CRITICAL_REGULATED_PATH_PROFILES)
    critical_cf = {pat.casefold() for pat in DEFAULT_CRITICAL_REGULATED_PATH_PROFILES}
    if path_profile_rules:
        for pat, prof in parse_path_profile_rules(path_profile_rules).items():
            effective_rules[pat] = "regulated" if pat.casefold() in critical_cf else prof
    return resolve_effective_profile_for_paths(changed_paths, default_profile=policy_profile or "regulated", path_profiles=effective_rules)


def delta_context_env_default(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    for name in ("CODE_MOWER_DELTA_CONTEXT", "CODE_MOWER_DELTA_AUDIT_CONTEXT"):
        raw = env.get(name)
        if raw is not None and raw.strip() != "":
            return raw.strip().lower() in {"1", "true", "yes", "on"}
    return False


def add_live_delta_policy_args(parser: argparse.ArgumentParser, env_text: Callable[[str], str | None]) -> None:
    parser.add_argument("--delta-context", action=argparse.BooleanOptionalAction, default=delta_context_env_default(), help="Enable or disable stateful prior-round delta re-audit context.")
    parser.add_argument("--policy-profile", default=env_text("CODE_MOWER_POLICY_PROFILE"), help="Optional blocker policy profile (solo, team, regulated).")
    parser.add_argument("--path-profile-rules", default=env_text("CODE_MOWER_PATH_PROFILE_RULES"), help="Optional path-to-profile rules (JSON object or comma-separated pattern=profile).")


def coerce_optional_policy_profile(policy_profile: str | PolicyProfile | None) -> PolicyProfile | None:
    if policy_profile is None:
        return None
    if isinstance(policy_profile, PolicyProfile):
        registered = POLICY_PROFILES.get(policy_profile.name)
        if registered is None or policy_profile != registered:
            raise ValueError(
                f"unregistered or mismatched policy profile {policy_profile.name!r}; "
                f"valid profiles: {_VALID_PROFILES_TEXT}"
            )
        return registered
    return resolve_policy_profile(policy_profile)


def blocker_count_for_severities(p0: int, p1: int, p2: int, p3: int, *, policy_profile: str | PolicyProfile | None = None) -> int:
    active = coerce_optional_policy_profile(policy_profile)
    if active is None:
        return p0 + p1 + p2
    counts = {"P0": p0, "P1": p1, "P2": p2, "P3": p3}
    return sum(counts[sev] for sev in active.blocking_severities)


def evaluate_verdict_counts(
    p0: int, p1: int, p2: int, p3: int, *, declared_verdict: str, policy_profile: str | PolicyProfile | None = None
) -> tuple[str | None, str, str | None]:
    active = coerce_optional_policy_profile(policy_profile)
    blockers = blocker_count_for_severities(p0, p1, p2, p3, policy_profile=active)
    profile_name = active.name if active is not None else None
    if blockers > 0:
        return "BLOCKED", ("structured verdict declared pass but blocker findings are present" if declared_verdict == "pass" else ""), profile_name
    if declared_verdict == "pass" or (active is not None and (p0 + p1 + p2) > 0):
        return "PASS", "", profile_name
    return None, "", profile_name


def apply_policy_profile_to_verdict(parsed: Any, profile: PolicyProfile | None) -> Any:
    active = coerce_optional_policy_profile(profile)
    if active is None or parsed.verdict == "UNKNOWN":
        return parsed
    verdict, _, profile_name = evaluate_verdict_counts(
        parsed.p0_count, parsed.p1_count, parsed.p2_count, parsed.p3_count,
        declared_verdict="pass" if parsed.verdict == "PASS" else "blocked", policy_profile=active,
    )
    return replace(parsed, verdict=verdict or parsed.verdict, policy_profile=profile_name)


def resolve_effective_profile_for_paths(
    changed_paths: Sequence[str] | None, *, default_profile: str = DEFAULT_POLICY_PROFILE, path_profiles: Mapping[str, str] | tuple[()] = ()
) -> PathProfileResolution:
    """Resolve the strictest effective policy profile for `changed_paths` (failing closed)."""
    if not isinstance(default_profile, str):
        raise ValueError(f"default policy profile must be a string; valid profiles: {_VALID_PROFILES_TEXT}")
    base_profile = resolve_policy_profile(default_profile)
    if path_profiles != () and not isinstance(path_profiles, Mapping):
        raise TypeError("path_profiles must be a mapping of POSIX path pattern to policy profile name")
    validated_rules = () if path_profiles == () else _validate_rule_entries(path_profiles.items())
    if changed_paths is not None and (isinstance(changed_paths, (str, bytes, bytearray, Mapping)) or not isinstance(changed_paths, Sequence)):
        raise TypeError("changed_paths must be a sequence of POSIX path strings or None")
    if changed_paths is None or len(changed_paths) == 0:
        if validated_rules:
            return PathProfileResolution(_strictest_profile(base_profile, POLICY_PROFILES["regulated"]), base_profile, failed_closed=True, reason="missing or empty changed paths with path overrides")
        return PathProfileResolution(base_profile, base_profile, reason="default profile")
    normalized_paths = [_normalize_changed_path(raw) for raw in changed_paths]
    if any(norm is None for norm in normalized_paths):
        return PathProfileResolution(_strictest_profile(base_profile, POLICY_PROFILES["regulated"]), base_profile, failed_closed=True, reason="invalid changed path entry")
    if not validated_rules:
        return PathProfileResolution(base_profile, base_profile, reason="default profile")
    effective: PolicyProfile | None = None
    matched_rules: list[tuple[str, str, str]] = []
    for path in normalized_paths:
        assert path is not None
        matches = [(pat, prof) for pat, prof in validated_rules if _pattern_matches_path(pat, path)]
        path_profile = _strictest_profile(*(prof for _, prof in matches)) if matches else base_profile
        matched_rules.extend((path, pat, prof.name) for pat, prof in matches)
        effective = path_profile if effective is None else _strictest_profile(effective, path_profile)
    assert effective is not None
    return PathProfileResolution(effective, base_profile, tuple(matched_rules), reason=f"matched {len(matched_rules)} path rule(s)" if matched_rules else "default profile")
