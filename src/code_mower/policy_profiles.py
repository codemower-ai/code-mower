"""Configurable blocker policy profiles (`solo`, `team`, `regulated`) (#1176)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

VALID_SEVERITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")
DEFAULT_POLICY_PROFILE = "team"
POLICY_PROFILE_NAMES: tuple[str, ...] = ("solo", "team", "regulated")
POLICY_PROFILE_STRICTNESS: Mapping[str, int] = MappingProxyType({"solo": 0, "team": 1, "regulated": 2})
DEFAULT_P2_ROUND_LIMIT_BY_PRESET: Mapping[str, int] = MappingProxyType({"solo": 2, "team": 4, "regulated": 6})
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


def default_p2_round_limit_for_preset(name: str | PolicyProfile | None = None, *, default: str = DEFAULT_POLICY_PROFILE) -> int:
    """Return the default P2 round limit for a canonical preset (`solo`: 2, `team`: 4, `regulated`: 6)."""
    profile = coerce_optional_policy_profile(name) if isinstance(name, PolicyProfile) else resolve_policy_profile(name, default=default)
    assert profile is not None
    return DEFAULT_P2_ROUND_LIMIT_BY_PRESET[profile.name]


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


_CONTROL_KNOBS_SCHEMA, _VERDICT_RECEIPT_SCHEMA = "code_mower.policyControlKnobs.v1", "code_mower.gateVerdictReceipt.v1"
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _seq_items(raw: Any) -> tuple[Any, ...]:
    return tuple(raw) if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)) else ()


def _clean_line(raw: Any) -> str:
    return _CONTROL_CHARS_RE.sub("", str(raw or "").strip())


def build_control_knobs_view(config: Mapping[str, Any]) -> dict[str, Any]:
    """Build the structured 6-control-knob effective policy view from a parsed `code-mower.yml`."""
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    from . import audit_limits, auto_approve as cm_auto_approve, config as cm_config, decisions as cm_decisions
    from .github_app.reconciler import DEFAULT_PROTECTED_PATH_PREFIXES

    raw_audit, raw_lanes, raw_owner = config.get("audit"), config.get("lanes"), config.get("owner_surface")
    for name, val in (("audit", raw_audit), ("lanes", raw_lanes), ("owner_surface", raw_owner)):
        if val is not None and not isinstance(val, Mapping):
            raise ValueError(f"{name} must be a mapping")
    excludes_author = config.get("merge_authority_excludes_author", True)
    if not isinstance(excludes_author, bool):
        raise ValueError("merge_authority_excludes_author must be true or false")
    profile = policy_profile_from_config(config)
    eff_blk = cm_config.effective_blocker_severities_from_config(config, include_path_escalations=False)
    esc_blk = cm_config.effective_blocker_severities_from_config(config, include_path_escalations=True)
    docs_only_blk = cm_config.configured_docs_only_severities(config, blocking_severities=eff_blk)
    p2_cfg, limits = cm_config.p2_cap_config_from_config(config), audit_limits.audit_limits_from_config(config)
    publisher = cm_config.gate_publisher_from_config(config)
    eff_prot = tuple(dict.fromkeys((*DEFAULT_PROTECTED_PATH_PREFIXES, *p2_cfg.protected_paths))) if publisher == "cloud_app" else p2_cfg.protected_paths
    raw_auto_approve = config.get("auto_approve")
    if "auto_approve" in config and not isinstance(raw_auto_approve, Mapping):
        raise ValueError("auto_approve must be a mapping")
    aa_policy = cm_auto_approve.parse_auto_approve_policy(raw_auto_approve, protected_paths=eff_prot)
    active = [(str(k), v) for k, v in (raw_lanes or {}).items() if isinstance(v, Mapping) and v.get("enabled_by_default", True) is not False]
    raw_wip = raw_owner.get("builder_wip_cap") if isinstance(raw_owner, Mapping) else None
    wip_cap = audit_limits.parse_positive_int(raw_wip, field_name="owner_surface.builder_wip_cap") if (raw_wip is not None and raw_wip != "") else 5
    raw_pr_lines = raw_audit.get("max_pr_lines") if isinstance(raw_audit, Mapping) else None
    max_pr_lines = audit_limits.parse_positive_int(raw_pr_lines, field_name="audit.max_pr_lines") if (raw_pr_lines is not None and raw_pr_lines != "") else 600
    owners = list(cm_decisions._configured_owner_login(raw_owner.get("owner_login"))) if isinstance(raw_owner, Mapping) else []
    return {
        "schema": _CONTROL_KNOBS_SCHEMA,
        "profile": {"name": profile.name, "explicit": isinstance(raw_audit, Mapping) and "policy_profile" in raw_audit, "description": profile.description},
        "severities": {"blocking": [s for s in VALID_SEVERITIES if s in eff_blk], "advisory": [s for s in VALID_SEVERITIES if s not in eff_blk], "critical_paths_blocking": [s for s in VALID_SEVERITIES if s in esc_blk], **({"docs_only_blocking": list(docs_only_blk)} if docs_only_blk is not None else {}), "p2_round_limit": p2_cfg.p2_round_limit, "p2_limit_require_owner": p2_cfg.p2_limit_require_owner},
        "reviewer_lanes": {"merge_authority": [k for k, v in active if v.get("merge_authority") is True], "informational": [k for k, v in active if v.get("merge_authority") is not True and v.get("informational") is True], "merge_authority_excludes_author": excludes_author},
        "gate": {"publisher": publisher, "owner_login": owners, "decision_authorities": list(cm_decisions.decision_authorities_from_config(config))},
        "protected_paths": {"paths": list(eff_prot), "is_default": not (isinstance(raw_audit, Mapping) and "protected_paths" in raw_audit)},
        "auto_approve": {**aa_policy.to_dict(), "protected_paths_human_mandatory": True},
        "budgets": {"max_diff_bytes": limits.max_diff_bytes, "max_diff_hard_limit_bytes": limits.max_diff_hard_limit_bytes, "max_pr_lines_advisory": max_pr_lines, "budget_usd": limits.budget_usd, "builder_wip_cap": wip_cap},
    }


def render_control_knobs_text(view: Mapping[str, Any]) -> str:
    """Render a crisp <=15-line 6-control-knob summary from `build_control_knobs_view`."""
    prof, sev, lanes, gate, prot, bud = view["profile"], view["severities"], view["reviewer_lanes"], view["gate"], view["protected_paths"], view["budgets"]
    p2_lim = "off" if sev["p2_round_limit"] is None else str(sev["p2_round_limit"])
    crit = sev.get("critical_paths_blocking") or []
    crit_note = f" | critical_paths={', '.join(crit)}" if crit and crit != sev["blocking"] else ""
    docs_blk = sev.get("docs_only_blocking") or []
    docs_note = f" | docs_only={', '.join(docs_blk)}" if docs_blk else ""
    budget_txt = f"${bud['budget_usd']}" if bud.get("budget_usd") else "auto"
    wip_txt = str(bud["builder_wip_cap"]) if bud.get("builder_wip_cap") is not None else "unset"
    aa = view.get("auto_approve") or {}
    if aa.get("enabled") is True:
        prefixes = ", ".join(aa.get("allowed_path_prefixes") or ()) or "none"
        aa_text = f"Auto-approve: ON (prefixes={prefixes}; protected paths permanently human-mandatory)"
    else:
        aa_text = "Auto-approve: OFF (default; protected paths human-mandatory)"
    return "\n".join([
        "Code Mower Policy - 6 Control Knobs",
        f"1. Profile:         {prof['name']} ({'configured' if prof.get('explicit') else 'default'})",
        f"2. Severities / P2: block={', '.join(sev['blocking'])} | advisory={', '.join(sev['advisory']) or 'none'}{crit_note}{docs_note} | p2_round_limit={p2_lim} (require_owner={str(bool(sev['p2_limit_require_owner'])).lower()})",
        f"3. Reviewer lanes:  merge_authority={', '.join(lanes['merge_authority']) or 'none'} | info={', '.join(lanes['informational']) or 'none'} | exclude_author={str(bool(lanes['merge_authority_excludes_author'])).lower()}",
        f"4. Gate publisher:  {gate['publisher']} | owner={', '.join(gate['owner_login']) or 'unset'} | authorities={', '.join(gate['decision_authorities']) or 'none'}",
        f"5. Protected paths: {', '.join(prot['paths']) or 'none'}{' (default)' if prot.get('is_default') else ''}",
        f"6. Size & budgets:  max_diff={bud['max_diff_bytes']}B (hard={bud['max_diff_hard_limit_bytes']}B) | max_pr_lines={bud.get('max_pr_lines_advisory', 600)} (advisory) | budget_usd={budget_txt} | builder_wip_cap={wip_txt}",
        aa_text,
    ]) + "\n"


def build_verdict_receipt(state: Mapping[str, Any]) -> dict[str, Any]:
    """Build a compact PR verdict receipt with an exact 1-step unblock command."""
    if not isinstance(state, Mapping):
        raise ValueError("verdict state must be a mapping")
    raw_pr = state.get("pr", state.get("pr_number"))
    if isinstance(raw_pr, bool) or not isinstance(raw_pr, int) or raw_pr < 1:
        raise ValueError("pr must be a positive integer")
    repo, head_sha = _clean_line(state.get("repo")), _clean_line(state.get("head_sha")).lower()
    if head_sha and not _FULL_SHA_RE.fullmatch(head_sha):
        raise ValueError("head_sha must be a 40-character hexadecimal commit SHA")
    labels = [_clean_line(n) for it in _seq_items(state.get("labels")) if isinstance((n := it.get("name") if isinstance(it, Mapping) else it), str) and _clean_line(n)]
    builder = _clean_line(state.get("builder")) or next((lbl.split(":", 1)[1].strip() for lbl in labels if lbl.lower().startswith("builder:") and lbl.split(":", 1)[1].strip()), "")
    vmap = {"pass": "PASS", "success": "PASS", "blocked": "BLOCKED", "failure": "BLOCKED", "error": "BLOCKED", "pending": "PENDING"}
    raw_v = next((c for key in ("verdict", "gate_state", "state") if (c := _clean_line(state.get(key)).lower()) in vmap), "")
    blocker_sevs = {str(s).strip().upper() for s in _seq_items(state.get("blocker_severities")) if str(s or "").strip()} or {"P0", "P1", "P2"}
    finding_ids: list[str] = []
    for it in _seq_items(state.get("blocking_findings")):
        if isinstance(it, Mapping):
            sev = _clean_line(it.get("severity")).upper()
            if it.get("blocking") is False or (sev and sev not in blocker_sevs) or (not sev and vmap.get(raw_v) == "PASS"):
                continue
            fid = _clean_line(it.get("finding_id"))
        else:
            if vmap.get(raw_v) == "PASS":
                continue
            fid = _clean_line(it)
        if fid and fid not in finding_ids:
            finding_ids.append(fid)
    lanes_out: dict[str, str] = {}
    if isinstance(raw_lanes := state.get("lanes"), Mapping):
        for name, info in raw_lanes.items():
            if isinstance(info, Mapping):
                lv = _clean_line(info.get("verdict") or info.get("status") or "pending").lower()
                cnts = [f"{info[k]} {k.upper()}" for k in ("p0", "p1", "p2") if type(info.get(k)) is int and info[k] > 0]
                lanes_out[_clean_line(name)] = f"{lv} ({', '.join(cnts)})" if cnts else lv
                if lv.startswith("blocked"):
                    finding_ids.extend(f for raw_f in _seq_items(info.get("finding_ids")) if isinstance(raw_f, str) and (f := _clean_line(raw_f)) and f not in finding_ids)
            else:
                lanes_out[_clean_line(name)] = _clean_line(info).lower() or "pending"
    else:
        for lbl in labels:
            for suf, st in (("-audit-blocked", "blocked"), ("-review-blocked", "blocked"), ("-audit-done", "pass"), ("-review-done", "pass")):
                if lbl.lower().endswith(suf):
                    lanes_out[lbl.lower()[: -len(suf)]] = st
        for lbl in labels:
            if (low := lbl.lower()).startswith("needs-") and low.endswith(("-audit", "-review")):
                lanes_out.setdefault(low[6:].removesuffix("-audit").removesuffix("-review"), "pending")
    holds = list(dict.fromkeys(s for key in ("holds", "reasons", "blockers") for h in _seq_items(state.get(key)) if (s := _clean_line(h))))
    desc_low = _clean_line(state.get("gate_description") or state.get("description")).lower()
    if vmap.get(raw_v) != "PASS" and "protected path" in desc_low and not any("protected_path" in h.lower() for h in holds):
        holds.append("p2_round_limit_protected_path_owner_checkin" if ("p2 cap" in desc_low or "owner check-in" in desc_low) else "protected_path_owner_approval_required")
    ci_status = _clean_line(state.get("ci_status") or "unknown").lower()
    audit_blocked = any(v.startswith("blocked") for v in lanes_out.values()) or "audit_blocked" in holds or bool(finding_ids)
    verdict = vmap[raw_v] if raw_v else ("BLOCKED" if (ci_status == "fail" or audit_blocked) else "PENDING")
    raw_p2 = state.get("p2_round_limit")
    p2_text = f"{raw_p2['counted']}/{raw_p2['limit']}" if isinstance(raw_p2, Mapping) and type(raw_p2.get("counted")) is int and type(raw_p2.get("limit")) is int else _clean_line(raw_p2)
    tail = "".join([f" --repo {shlex.quote(repo)}" if repo else "", f" --head-sha {head_sha}" if head_sha else ""])
    waive_cmd = ""
    if ci_status == "fail" or "ci_failed" in holds:
        unblock_cmd = "Fix failing CI checks and push"
    elif verdict == "PASS":
        unblock_cmd = f"Resolve gate hold(s): {', '.join(holds)}" if holds else ("Ready to merge (code-mower/gate PASS)" if ci_status == "pass" else ("Wait for pending CI checks to complete" if ci_status == "pending" else "Verify required CI checks before merging"))
    elif any(h.lower() in {"protected_path_owner_approval_required", "protected_path_approval_required"} for h in holds):
        unblock_cmd = f"code-mower decide --pr {raw_pr} --approve-protected-path{tail} --post" if head_sha else "Confirm exact PR head SHA before approving protected paths"
    elif audit_blocked:
        unblock_cmd = "Fix blocking findings and push"
        waive_cmd = f"code-mower decide --pr {raw_pr} --waive {shlex.quote(finding_ids[0])}{tail} --post" if (finding_ids and head_sha) else (f"code-mower audit-findings --repo {shlex.quote(repo)} --pr {raw_pr}" if repo else "")
    elif verdict == "BLOCKED":
        unblock_cmd = f"Resolve gate hold(s): {', '.join(holds)}" if holds else "Inspect code-mower/gate status details and push a fix"
    elif holds:
        unblock_cmd = f"Resolve gate hold(s): {', '.join(holds)}"
    else:
        unblock_cmd = "Wait for pending CI and audit lanes to complete"
    return {
        "schema": _VERDICT_RECEIPT_SCHEMA, "pr": raw_pr, "repo": repo, "head_sha": head_sha,
        "head_short": head_sha[:7] if head_sha else "unknown", "verdict": verdict, "publisher": _clean_line(state.get("publisher") or "unknown").lower() or "unknown",
        "builder": builder, "lanes": lanes_out, "holds": holds, "p2_round_limit": p2_text, "ci_status": ci_status,
        "blocking_finding_ids": finding_ids, "unblock_command": unblock_cmd, "waive_command": waive_cmd,
    }


def render_verdict_receipt(receipt: Mapping[str, Any]) -> str:
    """Render a compact 4-5 line PR Verdict Receipt."""
    lane_parts = [f"{k}: {v}" for k, v in (receipt.get("lanes") or {}).items()] + ([f"builder: {receipt['builder']}"] if receipt.get("builder") else [])
    hold_parts = ([", ".join(receipt["holds"])] if receipt.get("holds") else []) + ([f"p2_round_limit: {receipt['p2_round_limit']}"] if receipt.get("p2_round_limit") else []) + [f"CI: {receipt.get('ci_status') or 'unknown'}"]
    lines = [f"PR #{receipt['pr']} ({receipt['head_short']}) - {receipt['verdict']} [{receipt['publisher']}]", f"Lanes: {', '.join(lane_parts) or 'none'}", f"Holds: {' | '.join(hold_parts)}", f"Unblock: {receipt['unblock_command']}"]
    if receipt.get("waive_command"):
        lines.append(f"Waive:   {receipt['waive_command']}")
    return "\n".join(lines) + "\n"


def _run_gh_api_json(endpoint: str, *, paginate: bool = False) -> Any:
    cmd = ["gh", "api", *(["--paginate", "--slurp"] if paginate else []), endpoint]
    proc = subprocess.run(cmd, check=False, text=True, capture_output=True, timeout=20)
    if proc.returncode != 0:
        raise RuntimeError(f"gh api {endpoint} failed: {proc.stderr.strip() or f'exit {proc.returncode}'}")
    return json.loads(proc.stdout or "null")


def _collect_paginated(payload: Any, key: str | None = None) -> list[Any]:
    if key is None:
        items = list(_seq_items(payload))
        return [it for page in items for it in _seq_items(page)] if items and all(isinstance(p, list) for p in items) else items
    if isinstance(payload, Mapping):
        return list(_seq_items(payload.get(key)))
    return [it for page in _seq_items(payload) if isinstance(page, Mapping) for it in _seq_items(page.get(key))]


def _fetch_pr_gate_state(repo: str, pr: int, *, gh_runner: Callable[[str], Any] | None = None) -> dict[str, Any]:
    from .github_app.reconciler import _is_internal_code_mower_check

    call = (lambda ep, pag=False: _run_gh_api_json(ep, paginate=pag)) if gh_runner is None else (lambda ep, pag=False: gh_runner(ep))
    pr_obj = call(f"repos/{repo}/pulls/{pr}")
    if not isinstance(pr_obj, Mapping):
        raise ValueError("unexpected GitHub PR payload")
    head_sha = _clean_line(pr_obj["head"].get("sha") if isinstance(pr_obj.get("head"), Mapping) else "").lower()
    labels = [_clean_line(n) for it in _seq_items(pr_obj.get("labels")) if isinstance((n := it.get("name") if isinstance(it, Mapping) else it), str) and _clean_line(n)]
    raw_st = call(f"repos/{repo}/commits/{head_sha}/statuses?per_page=100", True) if head_sha else []
    statuses = _collect_paginated(raw_st, "statuses") if isinstance(raw_st, Mapping) else _collect_paginated(raw_st)
    gate_st = next((s for s in statuses if isinstance(s, Mapping) and str(s.get("context") or "").strip() == "code-mower/gate"), None) or {}
    gate_state, gate_desc = _clean_line(gate_st.get("state") or "pending").lower(), _clean_line(gate_st.get("description"))
    creator = _clean_line(gate_st["creator"].get("login") if isinstance(gate_st.get("creator"), Mapping) else "").lower()
    publisher = "actions" if creator == "github-actions[bot]" else ("cloud_app" if "code-mower" in creator else "unknown")
    ci_status, seen_ctx = "unknown", set()
    for st in statuses:
        ctx = str(st.get("context") or "").strip() if isinstance(st, Mapping) else ""
        if not ctx or _is_internal_code_mower_check(ctx, is_check_run=False) or ctx in seen_ctx:
            continue
        seen_ctx.add(ctx)
        sval = str(st.get("state") or "").lower()
        ci_status = "fail" if sval in {"failure", "error"} else ("pending" if sval == "pending" and ci_status != "fail" else ("pass" if sval == "success" and ci_status == "unknown" else ci_status))
    for run in (_collect_paginated(call(f"repos/{repo}/commits/{head_sha}/check-runs?per_page=100", True), "check_runs") if head_sha else []):
        if not isinstance(run, Mapping):
            continue
        app_slug = str(run["app"].get("slug") or "") if isinstance(run.get("app"), Mapping) else None
        if _is_internal_code_mower_check(str(run.get("name") or ""), app_slug=app_slug, is_check_run=True):
            continue
        conc = str(run.get("conclusion") or "").lower()
        ci_status = ("pending" if ci_status != "fail" else ci_status) if str(run.get("status") or "").lower() != "completed" else ("fail" if conc in {"failure", "timed_out", "cancelled", "action_required", "stale"} else ("pass" if conc == "success" and ci_status == "unknown" else ci_status))
    return {"pr": pr, "repo": repo, "head_sha": head_sha, "gate_state": gate_state, "gate_description": gate_desc, "publisher": publisher, "labels": labels, "holds": [gate_desc] if (gate_desc and gate_state != "success") else [], "ci_status": ci_status, "blocking_findings": []}


def main_policy(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for `code-mower policy` (`show`, `validate`, `preview-translate`)."""
    from . import config as cm_config, policy_spec

    parser = argparse.ArgumentParser(prog="code-mower policy", description="Inspect and validate Code Mower policy.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("show", "Show the 6 effective control knobs."), ("validate", "Validate .code-mower/policy.yml or code-mower.yml fail-closed.")):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--config", default=None), cmd.add_argument("--repo-root", default="."), cmd.add_argument("--json", action="store_true")
        if name == "show":
            cmd.add_argument("--cloud-projection", action="store_true", help="Emit zero-content-read Cloud Gate JSON policy projection.")
    pt = sub.add_parser("preview-translate", help="Preview translating CODEOWNERS and .claude/approvals.yml into .code-mower/policy.yml.")
    pt.add_argument("--repo-root", default="."), pt.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "preview-translate":
        try: preview = policy_spec.translate_existing_governance(Path(args.repo_root))  # noqa: E701
        except (cm_config.ConfigError, OSError, ValueError, TypeError) as exc: print(f"error: {exc}", file=sys.stderr); return 1  # noqa: E701, E702
        print(json.dumps(preview, indent=2, sort_keys=True) if args.json else policy_spec.render_translate_preview_text(preview), end="\n" if args.json else "")
        return 0
    if args.command == "validate":
        target_label, fmt, errors = str(args.config or ""), "unknown", []
        try:
            cfg, target, fmt = cm_config.load_repo_config_with_source(Path(args.repo_root), config_path=args.config)
            target_label = str(target)
            if fmt == "config_v1": errors.extend(f"{i.path}: {i.message}" for i in cm_config.validate_config(cfg))  # noqa: E701
            if not errors: build_control_knobs_view(cfg)  # noqa: E701
        except (cm_config.ConfigError, OSError, ValueError, TypeError) as exc: errors.append(str(exc))  # noqa: E701
        if args.json: print(json.dumps({"ok": not errors, "path": target_label, "format": fmt, "errors": errors}, indent=2, sort_keys=True))  # noqa: E701
        elif not errors: print(f"Policy OK ({target_label}, {fmt})")  # noqa: E701
        else: print("\n".join(f"error: {err}" for err in errors), file=sys.stderr)  # noqa: E701
        return 0 if not errors else 1
    try:
        cfg, target, fmt = cm_config.load_repo_config_with_source(Path(args.repo_root), config_path=args.config)
        view = build_control_knobs_view(cfg)
        if args.cloud_projection:
            from .github_app import policy_parity
            if fmt == "config_v1":
                if issues := cm_config.validate_config(cfg): raise ValueError("; ".join(f"{i.path}: {i.message}" for i in issues))  # noqa: E701
                policy_parity._validate_yaml_policy_identities(cfg)
            sev, gate, prot = view["severities"], view["gate"], view["protected_paths"]
            proj: dict[str, Any] = {"p2_round_limit": None if "P2" not in sev["critical_paths_blocking"] else sev["p2_round_limit"], "p2_limit_require_owner": bool(sev["p2_limit_require_owner"]), "protected_paths": list(prot["paths"]), "decision_authorities": list(dict.fromkeys(a.strip().lower() for a in gate["decision_authorities"] if a.strip())), "owner_logins": list(dict.fromkeys(o.strip().lower() for o in gate["owner_login"] if o.strip()))}
            if fmt == "policy_v2" or (isinstance(cfg.get("gate"), Mapping) and "publisher" in cfg["gate"]): proj["gate_publisher"] = gate["publisher"]  # noqa: E701
            rp = policy_parity._policy_from_config(cfg)
            if rp.blocker_severities != cm_config.VALID_BLOCKER_SEVERITIES: proj["blocker_severities"] = list(rp.blocker_severities)  # noqa: E701
            if rp.docs_only_severities is not None: proj["docs_only_severities"] = list(rp.docs_only_severities)  # noqa: E701
            if rp.effort is not None: proj["effort"] = rp.effort  # noqa: E701
            if rp.policy_profile is not None and (rp.policy_profile == "solo" or rp.blocker_severities != cm_config.VALID_BLOCKER_SEVERITIES): proj["policy_profile"] = rp.policy_profile  # noqa: E701
            if rp.p2_followup_issue is not None: proj["p2_followup_issue"] = rp.p2_followup_issue  # noqa: E701
            if not rp.ci_required: proj["ci_required"] = False  # noqa: E701
            if policy_parity.parse_repo_policy_projection(proj).policy_error is not None: raise ValueError("repo_policy_invalid")  # noqa: E701
            print(json.dumps(proj, indent=2, sort_keys=True))
            return 0
    except (cm_config.ConfigError, OSError, ValueError, TypeError) as exc: print(f"error: {exc}", file=sys.stderr); return 1  # noqa: E701, E702
    print(json.dumps(view, indent=2, sort_keys=True) if args.json else render_control_knobs_text(view), end="\n" if args.json else "")
    return 0


def main_gate(argv: Sequence[str] | None = None, *, gh_runner: Callable[[str], Any] | None = None) -> int:
    """Entrypoint for `code-mower gate explain`."""
    from . import decisions as cm_decisions

    parser = argparse.ArgumentParser(prog="code-mower gate", description="Inspect PR gate verdict receipts.")
    ex = parser.add_subparsers(dest="command", required=True).add_parser("explain", help="Print a compact 4-5 line PR Verdict Receipt and 1-step unblock command.")
    ex.add_argument("--pr", type=int, default=0), ex.add_argument("--repo", default=""), ex.add_argument("--verdict-json", default=""), ex.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.verdict_json:
            raw_obj = json.loads(Path(args.verdict_json).read_text(encoding="utf-8"))
            if not isinstance(raw_obj, Mapping):
                raise ValueError("--verdict-json must contain a JSON object")
            state = dict(raw_obj)
            if args.pr > 0:
                if (existing_pr := state.get("pr", state.get("pr_number"))) is not None and existing_pr != args.pr:
                    raise ValueError(f"--pr {args.pr} conflicts with verdict-json pr {existing_pr}")
                state["pr"] = args.pr
            if args.repo:
                cli_repo = cm_decisions._validate_repo_slug(args.repo)
                if (existing_repo := _clean_line(state.get("repo"))) and existing_repo.lower() != cli_repo.lower():
                    raise ValueError(f"--repo {cli_repo} conflicts with verdict-json repo {existing_repo}")
                state["repo"] = cli_repo
        else:
            if args.pr < 1:
                raise ValueError("--pr must be a positive integer")
            repo = cm_decisions._validate_repo_slug(args.repo) if args.repo else cm_decisions._detect_repo_slug()
            if not repo:
                raise ValueError("--repo is required when origin repository cannot be auto-detected")
            state = _fetch_pr_gate_state(repo, args.pr, gh_runner=gh_runner)
        receipt = build_verdict_receipt(state)
    except (OSError, json.JSONDecodeError, RuntimeError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(receipt, indent=2, sort_keys=True) if args.json else render_verdict_receipt(receipt), end="\n" if args.json else "")
    return 0
