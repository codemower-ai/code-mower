#!/usr/bin/env python3
"""Code Mower runtime policy loading, enforcement helpers, and config validation."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping

if __package__ in {None, "", "tools"}:
    try:
        from tools import audit_limits
    except ImportError:  # pragma: no cover - direct script execution fallback.
        import audit_limits  # type: ignore
    import branch_policy  # type: ignore
    import context_contract  # type: ignore
    import policy_profiles  # type: ignore
    import tracker_contract  # type: ignore
    import vendor_families  # type: ignore
else:  # pragma: no cover - exercised after package extraction.
    from . import audit_limits, branch_policy, context_contract, policy_profiles, tracker_contract, vendor_families


ALLOWED_AUDIT_KEYS = {
    "budget_usd",
    "max_diff_bytes",
    "max_diff_hard_limit_bytes",
    "max_pr_lines",
    "policy_profile",
    "blocker_severities",
    "docs_only_severities",
    "effort",
    "p2_round_limit",
    "p2_limit_require_owner",
    "p2_followup_issue",
    "protected_paths",
}
DEFAULT_P2_ROUND_LIMIT, DEFAULT_P2_LIMIT_REQUIRE_OWNER, DEFAULT_P2_FOLLOWUP_ISSUE = 4, False, "auto"
DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (".github/workflows/", "code-mower.yml", "CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS", ".code-mower/")
_POSITIVE_INT_STR_RE = re.compile(r"^[1-9][0-9]*$")
ALL_SEVERITIES, VALID_BLOCKER_SEVERITIES, DEFAULT_BLOCKER_SEVERITIES = ("P0", "P1", "P2", "P3"), ("P0", "P1", "P2"), ("P0", "P1", "P2")
MANDATORY_BLOCKER_SEVERITIES, MAX_TRUSTED_CONFIG_BYTES = frozenset({"P0", "P1"}), 128 * 1024
ALLOWED_PUBLICATION_KEYS = {"include_structured_findings"}
ALLOWED_STEWARD_KEYS = frozenset({"auto_update_branch", "surface_ci_failures"})
ALLOWED_GATE_KEYS, ALLOWED_GATE_PUBLISHERS, DEFAULT_GATE_PUBLISHER = frozenset({"publisher", "ci_required"}), frozenset({"actions", "cloud_app"}), "actions"
ALLOWED_BRANCH_PROTECTION_KEYS = frozenset({"enabled", "strict", "require_pr", "required_approvals", "required_checks", "require_gate"})
ALLOWED_BRANCH_PROTECTION_STAGES = ("auto", "ci", "gate")
_APPROVALS_STR_RE = re.compile(r"^[0-6]$")
SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
SAFE_GITHUB_LOGIN_RE = re.compile(r"^(?!-)(?!.*--)[A-Za-z0-9-]{1,39}(?<!-)(?:\[bot\])?$")
_SAFE_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_WORKFLOW_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*\.ya?ml$")
_SAFE_CRON_FIELD_RE = re.compile(r"^[A-Za-z0-9*/,-]+$")
_ALLOWED_LANE_TYPES = frozenset({"audit", "review"})
_ALLOWED_DRIVERS = frozenset({"local_cli", "manual", "hosted_bridge", "saas_event", "api_model"})
_ALLOWED_EVENTS = frozenset({"issue_comment", "pull_request_review", "check_run"})
_ALLOWED_SPEND_POLICIES = frozenset({"none", "local", "included", "paid"})
_UNSAFE_LABEL_CHARS = frozenset({"'", '"', "$", "`", "\n", "\r"})
_BUILDER_IDENTITY_SECTIONS = frozenset({"labels", "authors", "trailers", "branch_prefixes", "fix_round_mentions"})
_BUILDER_TRAILER_KEY_RE = re.compile(r"^CODE_MOWER_BUILDER\s*:\s*(.*?)\s*$", re.IGNORECASE)
_BUILDER_TRAILER_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_BUILDER_TRAILER_LANE_ALIASES = {**dict(vendor_families.LANE_AUTHOR_ALIASES), "grok_build": "cursor", "claude_audit": "claude", "devin_cli": "devin"}
POLICY_SPEC_REL_PATH, LEGACY_CONFIG_REL_PATH = ".code-mower/policy.yml", "code-mower.yml"
_DOCS_ONLY_ROOT_FILES = frozenset({"LICENSE", "NOTICE"})
_GIT_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


if __package__ in {None, "", "tools"}:
    try:
        from tools.yaml_subset import ConfigError, _YamlSubsetParser
    except ImportError:  # pragma: no cover - direct helper execution
        from yaml_subset import ConfigError, _YamlSubsetParser  # type: ignore
else:
    from .yaml_subset import ConfigError, _YamlSubsetParser


@dataclass(frozen=True)
class ConfigIssue:
    path: str
    message: str


@dataclass(frozen=True)
class RenderedPlan:
    text: str
    data: Mapping[str, Any]


def load_config_text(text: str) -> Mapping[str, Any]:
    parsed = _YamlSubsetParser(text).parse()
    if not isinstance(parsed, Mapping):
        raise ConfigError("top-level config must be a mapping")
    return parsed


def load_config(path: Path) -> Mapping[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"unable to read {path}: {exc}") from exc
    return load_config_text(text)


def resolve_repo_config_path(repo_root: Path | str = ".") -> Path:
    """Resolve `.code-mower/policy.yml` or legacy `code-mower.yml`, failing closed if ambiguous or escaping repo root."""
    root = Path(repo_root)
    policy_path, legacy_path = root / POLICY_SPEC_REL_PATH, root / LEGACY_CONFIG_REL_PATH
    has_policy, has_legacy = (policy_path.exists() or policy_path.is_symlink()), (legacy_path.exists() or legacy_path.is_symlink())
    if has_policy and has_legacy: raise ConfigError(f"ambiguous repo configuration: both {POLICY_SPEC_REL_PATH} and {LEGACY_CONFIG_REL_PATH} exist; remove one or pass an explicit config path")  # noqa: E701
    if not (has_policy or has_legacy): raise ConfigError(f"no Code Mower config found in {root} (expected {POLICY_SPEC_REL_PATH} or {LEGACY_CONFIG_REL_PATH})")  # noqa: E701
    chosen = policy_path if has_policy else legacy_path
    try: resolved = chosen.resolve(); resolved.relative_to(root.resolve())  # noqa: E701, E702
    except ValueError as exc: raise ConfigError(f"{chosen} escapes repository root") from exc  # noqa: E701
    if chosen.is_symlink() or (chosen.parent != root and chosen.parent.is_symlink()) or not resolved.is_file(): raise ConfigError(f"{chosen} must be a regular file")  # noqa: E701
    return chosen


def _import_policy_spec() -> Any:
    if __package__ in {None, "", "tools"}: import policy_spec; return policy_spec  # type: ignore  # noqa: E701, E702
    from . import policy_spec; return policy_spec  # noqa: E702


def _import_effort_tier() -> Any:
    if __package__ in {None, "", "tools"}: import effort_tier; return effort_tier  # type: ignore  # noqa: E701, E702
    from . import effort_tier; return effort_tier  # noqa: E702


def _assert_v1_or_omitted_version(raw: Mapping[str, Any]) -> None:
    if "version" in raw and (type(raw["version"]) not in {int, str} or raw["version"] not in {1, "1"}): raise ConfigError("unsupported config version; expected 1 or 2")  # noqa: E701


def load_repo_config_with_source(repo_root: Path | str = ".", *, config_path: Path | str | None = None) -> tuple[Mapping[str, Any], Path, str]:
    """Load `.code-mower/policy.yml` (compiled to internal config) or an explicitly passed config file."""
    policy_spec = _import_policy_spec()
    target = Path(config_path) if config_path is not None else resolve_repo_config_path(repo_root)
    raw = policy_spec._parse_strict_yaml(policy_spec._read_bounded_file(target, label=str(target)), label=str(target))
    if not isinstance(raw, Mapping): raise ConfigError("top-level config must be a mapping")  # noqa: E701
    if (target.name == "policy.yml" and (target.parent.name == ".code-mower" or target.resolve().parent.name == ".code-mower")) or policy_spec._is_v2_version(raw.get("version")):
        return policy_spec.compile_policy_spec_to_config(policy_spec.parse_policy_spec(raw)), target, "policy_v2"
    _assert_v1_or_omitted_version(raw)
    return raw, target, "config_v1"


def load_repo_config(repo_root: Path | str = ".", *, config_path: Path | str | None = None) -> Mapping[str, Any]:
    """Load repository policy/config mapping from `.code-mower/policy.yml` or an explicit path."""
    return load_repo_config_with_source(repo_root, config_path=config_path)[0]


def parse_blocker_severities(raw: Any, *, allow_csv: bool = False, field_name: str = "audit.blocker_severities") -> frozenset[str]:
    valid = ", ".join(VALID_BLOCKER_SEVERITIES)
    if raw is None:
        return frozenset(DEFAULT_BLOCKER_SEVERITIES)
    if isinstance(raw, str) and allow_csv:
        items: list[Any] = [p.strip() for p in raw.strip().split(",")] if raw.strip() else []
        if any(not item for item in items):
            raise ValueError(f"{field_name} contains an empty severity; expected {valid}")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    else:
        raise ValueError(f"{field_name} must be a list of severities from {valid}")
    if not items:
        raise ValueError(f"{field_name} must not be empty; P0 and P1 are mandatory")
    parsed: set[str] = set()
    for item in items:
        if not isinstance(item, str) or item.strip().upper() not in VALID_BLOCKER_SEVERITIES:
            raise ValueError(f"{field_name} contains an invalid severity; valid values: {valid}")
        parsed.add(item.strip().upper())
    if missing := sorted(MANDATORY_BLOCKER_SEVERITIES - parsed):
        raise ValueError(f"{field_name} must always include P0 and P1 (missing: {', '.join(missing)})")
    return frozenset(parsed)


def blocker_severity_terms(severities: Iterable[str] | None = None, *, arrow: str = "->") -> tuple[str, str, str]:
    parsed = parse_blocker_severities(severities)
    blocking, advisory = "/".join(s for s in VALID_BLOCKER_SEVERITIES if s in parsed), "/".join(s for s in ALL_SEVERITIES if s not in parsed)
    return blocking, advisory, f"any {blocking} {arrow} BLOCKED"


def format_blocker_policy(severities: Iterable[str] | None = None, *, arrow: str = "->") -> str:
    return blocker_severity_terms(severities, arrow=arrow)[2]


def configured_blocker_severities(config: Mapping[str, Any]) -> frozenset[str] | None:
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    raw_audit = config.get("audit")
    if raw_audit is None or (isinstance(raw_audit, Mapping) and "blocker_severities" not in raw_audit):
        return None
    if not isinstance(raw_audit, Mapping) or not isinstance(raw_audit.get("blocker_severities"), list):
        raise ValueError(f"audit.blocker_severities must be a list of severities from {', '.join(VALID_BLOCKER_SEVERITIES)}")
    return parse_blocker_severities(raw_audit["blocker_severities"], field_name="audit.blocker_severities")


def parse_docs_only_severities(
    raw: Any,
    *,
    blocking_severities: Iterable[str] = VALID_BLOCKER_SEVERITIES,
    field_name: str = "audit.docs_only_severities",
) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, (list, tuple)):
        raise ValueError(f"{field_name} must be a list of severities from {', '.join(VALID_BLOCKER_SEVERITIES)} or null")
    parsed = parse_blocker_severities(raw, field_name=field_name)
    base = parse_blocker_severities(tuple(blocking_severities), field_name="blocking.severities")
    if extra := sorted(parsed - base):
        raise ValueError(f"{field_name} must be a subset of blocking.severities (unexpected: {', '.join(extra)})")
    return tuple(s for s in VALID_BLOCKER_SEVERITIES if s in parsed)


def configured_docs_only_severities(
    config: Mapping[str, Any], *, blocking_severities: Iterable[str] | None = None
) -> tuple[str, ...] | None:
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    raw_audit = config.get("audit")
    if raw_audit is None or (isinstance(raw_audit, Mapping) and "docs_only_severities" not in raw_audit):
        return None
    if not isinstance(raw_audit, Mapping):
        raise ValueError("audit must be a mapping")
    base = blocking_severities if blocking_severities is not None else effective_blocker_severities_from_config(config, include_path_escalations=False)
    return parse_docs_only_severities(raw_audit["docs_only_severities"], blocking_severities=base, field_name="audit.docs_only_severities")


def configured_audit_effort(config: Mapping[str, Any]) -> str | None:
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    raw_audit = config.get("audit")
    if raw_audit is None or (isinstance(raw_audit, Mapping) and "effort" not in raw_audit):
        return None
    if not isinstance(raw_audit, Mapping):
        raise ValueError("audit must be a mapping")
    return _import_effort_tier().parse_audit_effort(raw_audit["effort"], field_name="audit.effort")


def is_docs_only_path(path: str) -> bool:
    """Return True iff `path` is a safe repo-relative pure-docs path (matching classify_ci_scope)."""
    if not isinstance(path, str) or not path or path != path.strip() or "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        return False
    parts = path.split("/")
    if any(p in {"", ".", ".."} or p.startswith(".") for p in parts):
        return False
    return (path in _DOCS_ONLY_ROOT_FILES or (path.endswith(".md") and len(path) > 3)) if len(parts) == 1 else (parts[0] == "docs" and (path == "docs/docs-manifest.yml" or (parts[-1].endswith(".md") and len(parts[-1]) > 3)))


def classify_raw_git_diff_docs_only(raw: bytes, *, protected_paths: Iterable[str] = DEFAULT_PROTECTED_PATHS, path_profile_rules: Mapping[str, str] | None = None) -> bool:
    """Fail-closed classifier for `git diff --no-renames --raw -z` output (100644 A/M pure docs only)."""
    if not isinstance(raw, (bytes, bytearray)) or not raw or not raw.endswith(b"\x00"):
        return False
    tokens = bytes(raw[:-1]).split(b"\x00")
    if not tokens or len(tokens) % 2 != 0:
        return False
    paths, seen_cf = [], set()
    for idx in range(0, len(tokens), 2):
        try: meta, rel_path = tokens[idx].decode("utf-8"), tokens[idx + 1].decode("utf-8")  # noqa: E701
        except UnicodeDecodeError: return False  # noqa: E701
        if not meta.startswith(":") or len(parts := meta[1:].split()) != 5:
            return False
        old_mode, new_mode, _o1, _o2, status = parts
        if not ((status == "A" and old_mode == "000000" and new_mode == "100644") or (status == "M" and old_mode == "100644" and new_mode == "100644")):
            return False
        if not is_docs_only_path(rel_path) or (cf := rel_path.casefold()) in seen_cf:
            return False
        seen_cf.add(cf); paths.append(rel_path)  # noqa: E702
    try:
        if not paths or matched_protected_paths(paths, tuple(dict.fromkeys((*DEFAULT_PROTECTED_PATHS, *protected_paths)))):
            return False
        parsed_rules = policy_profiles.parse_path_profile_rules(path_profile_rules) if path_profile_rules else {}
        return not any(policy_profiles._pattern_matches_path(pat, p) for p in paths for pat in (*policy_profiles.DEFAULT_CRITICAL_REGULATED_PATH_PROFILES, *parsed_rules))
    except ValueError:
        return False


def is_git_diff_docs_only(repo_root: Path | str, base_ref: str, head_ref: str, *, protected_paths: Iterable[str] = DEFAULT_PROTECTED_PATHS, path_profile_rules: Mapping[str, str] | None = None) -> bool:
    """Return True iff `merge_base(base_ref, head_ref)..head_ref` is non-empty 100644 A/M pure docs with zero protected hits."""
    if not isinstance(base_ref, str) or not isinstance(head_ref, str) or not (base_clean := base_ref.strip()) or not (head_clean := head_ref.strip()) or base_clean != base_ref or head_clean != head_ref or base_clean.startswith("-") or head_clean.startswith("-"):
        return False
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"}
    try:
        def _git(args: list[str], *, text: bool = True) -> subprocess.CompletedProcess[Any]:
            return subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=text, check=False, timeout=30, stdin=subprocess.DEVNULL, env=env)
        base_res, head_res = _git(["rev-parse", "--verify", "--quiet", f"{base_clean}^{{commit}}"]), _git(["rev-parse", "--verify", "--quiet", f"{head_clean}^{{commit}}"])
        base_sha, head_sha = str(base_res.stdout or "").strip().lower(), str(head_res.stdout or "").strip().lower()
        if base_res.returncode != 0 or head_res.returncode != 0 or not _GIT_SHA40_RE.fullmatch(base_sha) or not _GIT_SHA40_RE.fullmatch(head_sha):
            return False
        mb_res = _git(["merge-base", "--all", base_sha, head_sha])
        mb_lines = [ln.strip().lower() for ln in str(mb_res.stdout or "").splitlines() if ln.strip()]
        if mb_res.returncode != 0 or len(mb_lines) != 1 or not _GIT_SHA40_RE.fullmatch(mb_lines[0]):
            return False
        diff_res = _git(["diff", "--no-ext-diff", "--no-textconv", "--no-relative", "--ignore-submodules=none", "--no-renames", "--raw", "-z", mb_lines[0], head_sha, "--"], text=False)
        return diff_res.returncode == 0 and classify_raw_git_diff_docs_only(diff_res.stdout, protected_paths=protected_paths, path_profile_rules=path_profile_rules)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def resolve_docs_only_blocker_severities(local_repo: Path | str, trusted_ref: str, head_ref: str, run_git: Any, *, effective_blockers: frozenset[str], path_profile_rules: Mapping[str, str] | None = None) -> tuple[frozenset[str], bool]:
    """Return `(narrowed_blockers, True)` iff trusted base config opts into `docs_only_severities` and git diff is strictly docs-only."""
    try:
        cfg, _ = read_trusted_repo_config(Path(local_repo), trusted_ref, run_git)
        if cfg is None or (docs_only := configured_docs_only_severities(cfg)) is None or not ((narrowed := frozenset(docs_only)) < effective_blockers):
            return effective_blockers, False
        prot, raw_audit = protected_paths_from_config(cfg), cfg.get("audit")
        cfg_rules = raw_audit.get("path_profile_rules") if isinstance(raw_audit, Mapping) else None
        merged_rules: dict[str, str] = {}
        if cfg_rules is not None:
            if not isinstance(cfg_rules, Mapping):
                return effective_blockers, False
            merged_rules.update(policy_profiles.parse_path_profile_rules(cfg_rules))
        if path_profile_rules:
            merged_rules.update(policy_profiles.parse_path_profile_rules(path_profile_rules))
    except Exception:
        return effective_blockers, False
    return (narrowed, True) if is_git_diff_docs_only(local_repo, trusted_ref, head_ref, protected_paths=prot, path_profile_rules=merged_rules or None) else (effective_blockers, False)


@dataclass(frozen=True)
class P2CapConfig:
    p2_round_limit: int | None = DEFAULT_P2_ROUND_LIMIT
    p2_limit_require_owner: bool = DEFAULT_P2_LIMIT_REQUIRE_OWNER
    p2_followup_issue: str | int = DEFAULT_P2_FOLLOWUP_ISSUE
    protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS


def parse_protected_paths(raw: Any, *, field_name: str = "audit.protected_paths") -> tuple[str, ...]:
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, (list, tuple)):
        raise ValueError(f"{field_name} must be a list of relative POSIX paths")
    try:
        return tuple(dict.fromkeys(policy_profiles._validate_path_pattern(item) for item in raw))
    except ValueError as exc:
        raise ValueError(f"{field_name}: {exc}") from None


def protected_paths_from_config(config: Mapping[str, Any]) -> tuple[str, ...]:
    if not isinstance(config, Mapping) or ((raw_audit := config.get("audit")) is not None and not isinstance(raw_audit, Mapping)):
        raise ValueError("config and audit must be mappings")
    return parse_protected_paths(raw_audit["protected_paths"]) if isinstance(raw_audit, Mapping) and "protected_paths" in raw_audit else DEFAULT_PROTECTED_PATHS


def matched_protected_paths(changed_paths: Iterable[str], protected_paths: Iterable[str] = DEFAULT_PROTECTED_PATHS) -> tuple[str, ...]:
    """Return sorted changed paths matching any repo-root-anchored protected path rule."""
    if not (rules := parse_protected_paths(tuple(protected_paths), field_name="protected_paths")):
        return ()
    norms = [policy_profiles._normalize_changed_path(p) for p in changed_paths]
    if any(n is None for n in norms):
        raise ValueError("invalid changed path")
    return tuple(sorted({n for n in norms if n and any((n.casefold().startswith(rcf) or n.casefold() == rcf.rstrip("/")) if (rcf := pat.casefold()).endswith("/") else (n.casefold() == rcf or n.casefold().startswith(f"{rcf}/")) for pat in rules)}))


def _parse_strict_positive_int(raw: Any, *, field_name: str, expected: str) -> int:
    if not isinstance(raw, bool) and isinstance(raw, int) and raw >= 1:
        return raw
    if isinstance(raw, str) and _POSITIVE_INT_STR_RE.fullmatch(raw):
        return int(raw, 10)
    raise ValueError(f"{field_name} must be {expected}")


def parse_p2_round_limit(raw: Any, *, field_name: str = "audit.p2_round_limit") -> int | None:
    return None if raw is None else _parse_strict_positive_int(raw, field_name=field_name, expected="an integer >= 1 or null")


def parse_p2_limit_require_owner(raw: Any, *, field_name: str = "audit.p2_limit_require_owner") -> bool:
    if not isinstance(raw, bool):
        raise ValueError(f"{field_name} must be true or false")
    return raw


def parse_p2_followup_issue(raw: Any, *, field_name: str = "audit.p2_followup_issue") -> str | int:
    if isinstance(raw, str) and raw == "auto":
        return "auto"
    return _parse_strict_positive_int(raw, field_name=field_name, expected="'auto' or a positive integer issue number")


def p2_cap_config_from_config(config: Mapping[str, Any]) -> P2CapConfig:
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    raw_audit = config.get("audit")
    if raw_audit is None:
        return P2CapConfig()
    if not isinstance(raw_audit, Mapping):
        raise ValueError("audit must be a mapping")
    profile = (
        policy_profiles.policy_profile_from_config(config)
        if ("p2_round_limit" not in raw_audit or "p2_limit_require_owner" not in raw_audit)
        else None
    )
    p2_limit = (
        parse_p2_round_limit(raw_audit["p2_round_limit"])
        if "p2_round_limit" in raw_audit
        else policy_profiles.default_p2_round_limit_for_preset(profile)
    )
    require_owner = (
        parse_p2_limit_require_owner(raw_audit["p2_limit_require_owner"])
        if "p2_limit_require_owner" in raw_audit
        else (profile.name == "regulated" if profile is not None else DEFAULT_P2_LIMIT_REQUIRE_OWNER)
    )
    return P2CapConfig(
        p2_round_limit=p2_limit,
        p2_limit_require_owner=require_owner,
        p2_followup_issue=parse_p2_followup_issue(raw_audit["p2_followup_issue"]) if "p2_followup_issue" in raw_audit else DEFAULT_P2_FOLLOWUP_ISSUE,
        protected_paths=parse_protected_paths(raw_audit["protected_paths"]) if "protected_paths" in raw_audit else DEFAULT_PROTECTED_PATHS,
    )


def resolve_effective_blocker_severities(blocker_severities: Iterable[str] | None, active_profile: Any = None) -> tuple[frozenset[str] | None, frozenset[str]]:
    parsed, prof = (parse_blocker_severities(blocker_severities) if blocker_severities is not None else None), (frozenset(active_profile.blocking_severities) if active_profile is not None else None)
    return (parsed, parsed | prof if prof is not None else parsed) if parsed is not None else (None, prof or frozenset(DEFAULT_BLOCKER_SEVERITIES))


def effective_blocker_severities_from_config(
    config: Mapping[str, Any],
    *,
    include_path_escalations: bool = True,
    path_profile_rules: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """Return effective blocker severities combining `audit.blocker_severities`, explicit `audit.policy_profile`, and path-escalation policies."""
    raw_audit = config.get("audit")
    profile_obj = (
        policy_profiles.policy_profile_from_config(config)
        if isinstance(raw_audit, Mapping) and "policy_profile" in raw_audit
        else None
    )
    _, effective = resolve_effective_blocker_severities(configured_blocker_severities(config), profile_obj)
    if not include_path_escalations:
        return effective
    escalated = set(effective)
    rules = dict(policy_profiles.DEFAULT_CRITICAL_REGULATED_PATH_PROFILES)
    critical_cf = {pat.casefold() for pat in policy_profiles.DEFAULT_CRITICAL_REGULATED_PATH_PROFILES}
    if path_profile_rules:
        for pat, prof in policy_profiles.parse_path_profile_rules(path_profile_rules).items():
            rules[pat] = "regulated" if pat.casefold() in critical_cf else prof
    for profile_name in rules.values():
        escalated.update(policy_profiles.resolve_policy_profile(profile_name).blocking_severities)
    return frozenset(escalated)


def parse_trusted_config_blob_size(listing: str, *, expected_path: str = POLICY_SPEC_REL_PATH, max_bytes: int = MAX_TRUSTED_CONFIG_BYTES) -> int | None:
    text = str(listing or "").strip()
    if not text:
        return None
    parts = text.split(None, 4)
    if len(text.splitlines()) != 1 or len(parts) != 5 or not parts[0].startswith("100") or parts[1] != "blob" or parts[4] != expected_path:
        raise ValueError(f"repository {expected_path} must be a regular file")
    if not (0 <= (size := int(parts[3])) <= max_bytes):
        raise ValueError(f"repository {expected_path} exceeds maximum config size")
    return size


def read_trusted_repo_config(local_repo: Path, trusted_ref: str, run_git: Any, *, max_bytes: int = MAX_TRUSTED_CONFIG_BYTES) -> tuple[Mapping[str, Any] | None, str | None]:
    """Read trusted `.code-mower/policy.yml` (Policy Spec v2) from `trusted_ref`, failing closed if legacy `code-mower.yml` is present."""
    policy_spec = _import_policy_spec()
    lines = [ln for ln in str(run_git(local_repo, ["ls-tree", "-l", "--full-tree", trusted_ref, "--", LEGACY_CONFIG_REL_PATH, POLICY_SPEC_REL_PATH]) or "").splitlines() if ln.strip()]
    if not lines: return None, None  # noqa: E701
    if len(lines) > 1: raise ConfigError(f"ambiguous base config: both {POLICY_SPEC_REL_PATH} and {LEGACY_CONFIG_REL_PATH} exist")  # noqa: E701
    if not lines[0].endswith(f"\t{POLICY_SPEC_REL_PATH}"):
        raise ConfigError(f"legacy {LEGACY_CONFIG_REL_PATH} is unsupported in v4.0; migrate to {POLICY_SPEC_REL_PATH}")
    if parse_trusted_config_blob_size(lines[0], expected_path=POLICY_SPEC_REL_PATH, max_bytes=max_bytes) is None: return None, None  # noqa: E701
    raw_text = str(run_git(local_repo, ["show", f"{trusted_ref}:{POLICY_SPEC_REL_PATH}"]) or "")
    if len(raw_text.encode("utf-8")) > max_bytes: raise ConfigError(f"repository {POLICY_SPEC_REL_PATH} exceeds maximum config size")  # noqa: E701
    raw = policy_spec._parse_strict_yaml(raw_text, label=POLICY_SPEC_REL_PATH)
    if not isinstance(raw, Mapping): raise ConfigError("top-level config must be a mapping")  # noqa: E701
    return policy_spec.compile_policy_spec_to_config(policy_spec.parse_policy_spec(raw)), POLICY_SPEC_REL_PATH


def load_trusted_audit_policy(local_repo: Path, trusted_ref: str, run_git: Any) -> tuple[frozenset[str] | None, str | None]:
    try:
        cfg, _ = read_trusted_repo_config(local_repo, trusted_ref, run_git)
        if cfg is None: return None, None  # noqa: E701
        blockers, raw_audit = configured_blocker_severities(cfg), cfg.get("audit")
        profile_obj = policy_profiles.policy_profile_from_config(cfg) if isinstance(raw_audit, Mapping) and "policy_profile" in raw_audit else None
        return ((blockers or frozenset()) | frozenset(profile_obj.blocking_severities) if profile_obj else blockers), (profile_obj.name if profile_obj else None)
    except Exception:
        print("  blocker policy: invalid audit policy config in base config; failing closed to P0/P1/P2", file=sys.stderr, flush=True)
        return frozenset(DEFAULT_BLOCKER_SEVERITIES), None


def load_trusted_blocker_severities(local_repo: Path, trusted_ref: str, run_git: Any) -> frozenset[str] | None:
    return load_trusted_audit_policy(local_repo, trusted_ref, run_git)[0]


def resolve_live_blocker_policy(policy_profile: str | None, path_profile_rules: Mapping[str, str] | None, blocker_severities: frozenset[str] | None, changed_paths: Any) -> tuple[Any, frozenset[str], frozenset[str] | None]:
    policy_res = policy_profiles.resolve_live_audit_profile(policy_profile, path_profile_rules, changed_paths)
    if policy_res is None and blocker_severities is not None and (crit := policy_profiles.resolve_live_audit_profile("solo", None, changed_paths)) is not None and crit.profile.name == "regulated":
        policy_res = crit
    floor = (blocker_severities | frozenset(policy_profiles.resolve_policy_profile(policy_profile).blocking_severities)) if (blocker_severities is not None and policy_profile is not None) else blocker_severities
    _, effective = resolve_effective_blocker_severities(floor, policy_res.profile if policy_res is not None else None)
    return policy_res, effective, (effective if blocker_severities is not None else None)


def merge_trusted_audit_policy(current_blockers: frozenset[str] | None, current_profile: str | None, trusted_blockers: frozenset[str] | None, trusted_profile: str | None) -> tuple[frozenset[str] | None, str | None]:
    merged_profile = max((current_profile, trusted_profile), key=lambda n: policy_profiles.POLICY_PROFILE_STRICTNESS[n]) if (current_profile and trusted_profile) else (current_profile or trusted_profile)
    merged_blockers = (current_blockers | trusted_blockers) if (current_blockers is not None and trusted_blockers is not None) else (current_blockers if current_blockers is not None else trusted_blockers)
    return merged_blockers, merged_profile


def evaluate_blocker_verdict(p0: int, p1: int, p2: int, p3: int, *, declared_verdict: str, blocker_severities: Iterable[str] | None = None, active_profile: Any = None) -> tuple[str | None, str, str | None]:
    parsed, effective = resolve_effective_blocker_severities(blocker_severities, active_profile)
    if parsed is None:
        return policy_profiles.evaluate_verdict_counts(p0, p1, p2, p3, declared_verdict=declared_verdict, policy_profile=active_profile)
    counts, profile_name = {"P0": p0, "P1": p1, "P2": p2, "P3": p3}, (active_profile.name if active_profile is not None else None)
    if sum(counts[s] for s in effective) > 0:
        return "BLOCKED", ("structured verdict declared pass but blocker findings are present" if declared_verdict == "pass" else ""), profile_name
    if declared_verdict == "pass" or any(counts[s] > 0 for s in (frozenset(DEFAULT_BLOCKER_SEVERITIES) - effective)):
        return "PASS", "", profile_name
    return None, "", profile_name


def apply_blocker_severities_to_verdict(parsed: Any, blocker_severities: frozenset[str] | None, *, policy_profile: Any = None) -> Any:
    active_profile = policy_profiles.coerce_optional_policy_profile(policy_profile if policy_profile is not None else parsed.policy_profile)
    if parsed.verdict == "UNKNOWN" or (blocker_severities is None and active_profile is None):
        return parsed
    if blocker_severities is None:
        return policy_profiles.apply_policy_profile_to_verdict(parsed, active_profile)
    _, effective = resolve_effective_blocker_severities(blocker_severities, active_profile)
    verdict, note, profile_name = evaluate_blocker_verdict(parsed.p0_count, parsed.p1_count, parsed.p2_count, parsed.p3_count, declared_verdict="pass" if parsed.verdict == "PASS" else "blocked", blocker_severities=effective, active_profile=active_profile)
    return replace(parsed, verdict=verdict or parsed.verdict, mismatch_note=parsed.mismatch_note or note, policy_profile=profile_name, blocker_severities=effective)


def format_verdict_policy_note(parsed: Any, *, default_arrow: str = "->") -> str:
    blockers = getattr(parsed, "blocker_severities", None)
    if parsed.policy_profile and (blockers is None or frozenset(blockers) == frozenset(policy_profiles.resolve_policy_profile(parsed.policy_profile).blocking_severities)):
        return policy_profiles.format_comment_policy_note(parsed.policy_profile, arrow=default_arrow)
    return f"(blocker policy: {format_blocker_policy(blockers)})" if blockers is not None else policy_profiles.format_comment_policy_note(None, arrow=default_arrow)


def publication_settings_from_config(config: Mapping[str, Any]) -> dict[str, bool]:
    """Return normalized publication policy flags (defaulting to metadata-only)."""
    raw = config.get("publication")
    if raw is None:
        return {"include_structured_findings": False}
    if not isinstance(raw, Mapping):
        raise ValueError("publication must be a mapping")
    for key in raw:
        if key not in ALLOWED_PUBLICATION_KEYS:
            raise ValueError(f"publication.{key} must be include_structured_findings")
    value = raw.get("include_structured_findings", False)
    if not isinstance(value, bool):
        raise ValueError("publication.include_structured_findings must be true or false")
    return {"include_structured_findings": value}


def steward_settings_from_config(config: Mapping[str, Any]) -> dict[str, bool]:
    """Return normalized PR steward policy flags (both disabled by default)."""
    if not isinstance(config, Mapping): raise ValueError("config must be a mapping")  # noqa: E701
    if "steward" not in config: return {"auto_update_branch": False, "surface_ci_failures": False}  # noqa: E701
    if not isinstance(raw := config.get("steward"), Mapping): raise ValueError("steward must be a mapping")  # noqa: E701
    if extra := sorted(set(raw) - ALLOWED_STEWARD_KEYS): raise ValueError(f"steward.{extra[0]} must be one of {', '.join(sorted(ALLOWED_STEWARD_KEYS))}")  # noqa: E701
    out: dict[str, bool] = {}
    for key in ("auto_update_branch", "surface_ci_failures"):
        if type(val := raw.get(key, False)) is not bool: raise ValueError(f"steward.{key} must be true or false")  # noqa: E701
        out[key] = val
    return out


def parse_gate_publisher(raw: Any, *, field_name: str = "gate.publisher") -> str:
    if not isinstance(raw, str) or raw not in ALLOWED_GATE_PUBLISHERS:
        raise ValueError(f"{field_name} must be one of {', '.join(sorted(ALLOWED_GATE_PUBLISHERS))}")
    return raw


def parse_gate_ci_required(raw: Any, *, field_name: str = "gate.ci_required") -> bool:
    if type(raw) is not bool:
        raise ValueError(f"{field_name} must be true or false")
    return raw


def gate_ci_required_from_config(config: Mapping[str, Any] | None) -> bool:
    if config is None or (isinstance(config, Mapping) and (raw_gate := config.get("gate")) is None):
        return True
    if not isinstance(config, Mapping) or not isinstance(raw_gate, Mapping):
        raise ValueError("config and gate must be mappings")
    if extra := sorted(set(raw_gate) - ALLOWED_GATE_KEYS):
        raise ValueError(f"gate.{extra[0]} must be one of {', '.join(sorted(ALLOWED_GATE_KEYS))}")
    return parse_gate_ci_required(raw_gate["ci_required"]) if "ci_required" in raw_gate else True


def gate_publisher_from_config(config: Mapping[str, Any] | None) -> str:
    if config is None or (isinstance(config, Mapping) and (raw_gate := config.get("gate")) is None):
        return DEFAULT_GATE_PUBLISHER
    if not isinstance(config, Mapping) or not isinstance(raw_gate, Mapping):
        raise ValueError("config and gate must be mappings")
    if extra := sorted(set(raw_gate) - ALLOWED_GATE_KEYS):
        raise ValueError(f"gate.{extra[0]} must be one of {', '.join(sorted(ALLOWED_GATE_KEYS))}")
    return parse_gate_publisher(raw_gate["publisher"]) if "publisher" in raw_gate else DEFAULT_GATE_PUBLISHER


@dataclass(frozen=True)
class BranchProtectionConfig:
    enabled: bool = False; strict: bool = False; require_pr: bool = True; required_approvals: int = 0; required_checks: str | tuple[str, ...] = "auto"; require_gate: str = "auto"  # noqa: E702


def parse_branch_protection_stage(raw: Any, *, field_name: str = "branch_protection.require_gate") -> str:
    if isinstance(raw, str) and raw in ALLOWED_BRANCH_PROTECTION_STAGES: return raw  # noqa: E701
    raise ValueError(f"{field_name} must be one of {', '.join(ALLOWED_BRANCH_PROTECTION_STAGES)}")


def parse_branch_protection_required_approvals(raw: Any, *, field_name: str = "branch_protection.required_approvals") -> int:
    if not isinstance(raw, bool) and isinstance(raw, int) and 0 <= raw <= 6: return raw  # noqa: E701
    if isinstance(raw, str) and _APPROVALS_STR_RE.fullmatch(raw): return int(raw, 10)  # noqa: E701
    raise ValueError(f"{field_name} must be an integer between 0 and 6")


def parse_branch_protection_required_checks(raw: Any, *, field_name: str = "branch_protection.required_checks") -> str | tuple[str, ...]:
    if raw == "auto": return "auto"  # noqa: E701
    if isinstance(raw, (list, tuple)) and all(isinstance(i, str) and i.strip() == i and 0 < len(i) <= 255 and not any(ord(c) < 32 for c in i) for i in raw):
        if any(i.casefold() == "code-mower/gate" for i in raw): raise ValueError(f"{field_name} must list CI checks only; use branch_protection.require_gate for code-mower/gate")  # noqa: E701
        return tuple(dict.fromkeys(raw))
    raise ValueError(f"{field_name} must be 'auto' or a list of non-empty single-line check names")


def branch_protection_from_config(config: Mapping[str, Any] | None) -> BranchProtectionConfig:
    if config is None or (isinstance(config, Mapping) and (raw_bp := config.get("branch_protection")) is None): return BranchProtectionConfig()  # noqa: E701
    if not isinstance(config, Mapping) or not isinstance(raw_bp, Mapping): raise ValueError("branch_protection must be a mapping")  # noqa: E701
    if extra := sorted(set(raw_bp) - ALLOWED_BRANCH_PROTECTION_KEYS): raise ValueError(f"branch_protection.{extra[0]} must be one of {', '.join(sorted(ALLOWED_BRANCH_PROTECTION_KEYS))}")  # noqa: E701
    enabled, strict, require_pr = raw_bp.get("enabled", False), raw_bp.get("strict", False), raw_bp.get("require_pr", True)
    for key, val in (("enabled", enabled), ("strict", strict), ("require_pr", require_pr)):
        if not isinstance(val, bool): raise ValueError(f"branch_protection.{key} must be true or false")  # noqa: E701
    approvals = parse_branch_protection_required_approvals(raw_bp["required_approvals"]) if "required_approvals" in raw_bp else 0
    if not require_pr and approvals > 0: raise ValueError("branch_protection.required_approvals must be 0 when branch_protection.require_pr is false")  # noqa: E701
    return BranchProtectionConfig(enabled=enabled, strict=strict, require_pr=require_pr, required_approvals=approvals, required_checks=parse_branch_protection_required_checks(raw_bp["required_checks"]) if "required_checks" in raw_bp else "auto", require_gate=parse_branch_protection_stage(raw_bp["require_gate"]) if "require_gate" in raw_bp else "auto")


def _is_safe_label(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and not any(ch in _UNSAFE_LABEL_CHARS for ch in value)


def _is_safe_workflow_path(value: Any) -> bool:
    if not isinstance(value, str) or "\\" in value:
        return False
    parts = value.split("/")
    return len(parts) == 3 and parts[0] == ".github" and parts[1] == "workflows" and _SAFE_WORKFLOW_FILENAME_RE.fullmatch(parts[2]) is not None


def _validate_login_items(value: Any, path: str, issues: list[ConfigIssue]) -> None:
    if value is None or value == "":
        return
    items = [p.strip() for p in value.split(",") if p.strip()] if isinstance(value, str) else value if isinstance(value, list) else None
    if items is None:
        issues.append(ConfigIssue(path, "must be a string or list of GitHub logins"))
        return
    for idx, item in enumerate(items):
        if not isinstance(item, str) or not SAFE_GITHUB_LOGIN_RE.fullmatch(item):
            issues.append(ConfigIssue(f"{path}[{idx}]", "must be a valid GitHub login"))


def _is_safe_cron(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and "\n" not in value and "\r" not in value and len(fields := value.split()) == 5 and all(_SAFE_CRON_FIELD_RE.fullmatch(f) for f in fields)


def _validate_safe_label_items(value: Any, path: str, issues: list[ConfigIssue]) -> None:
    if value is None or value == "":
        return
    items = [p.strip() for p in value.split(",") if p.strip()] if isinstance(value, str) else value if isinstance(value, list) else None
    if items is None:
        issues.append(ConfigIssue(path, "must be a string or list of safe labels"))
        return
    for idx, item in enumerate(items):
        if not _is_safe_label(item):
            issues.append(ConfigIssue(f"{path}[{idx}]", "must be a safe non-empty label"))


def _validate_tracker_and_owner_surface(config: Mapping[str, Any], issues: list[ConfigIssue]) -> None:
    if (raw_tr := config.get("tracker")) is not None:
        if not isinstance(raw_tr, Mapping):
            issues.append(ConfigIssue("tracker", "must be a mapping"))
        else:
            issues.extend(ConfigIssue(f"tracker.{k}", "unknown tracker key") for k in raw_tr if k not in {"kind", "jira_cloud"})
            kind = raw_tr.get("kind", "github")
            if kind not in tracker_contract.TRACKER_KINDS:
                issues.append(ConfigIssue("tracker.kind", f"must be one of {sorted(tracker_contract.TRACKER_KINDS)}"))
            elif kind == "jira_cloud":
                jc = raw_tr.get("jira_cloud")
                if not isinstance(jc, Mapping):
                    issues.append(ConfigIssue("tracker.jira_cloud", "jira_cloud kind requires a tracker.jira_cloud mapping"))
                else:
                    allowed_jc = {"site_url", "cloud_id", "project_id", "project_key", "issue_type_id", "jql", "status_category_map", "field_mappings", "mutations", "sync"}
                    issues.extend(ConfigIssue(f"tracker.jira_cloud.{k}", "unknown tracker.jira_cloud key") for k in jc if k not in allowed_jc)
                    if not isinstance(su := jc.get("site_url"), str) or not su.startswith("https://"):
                        issues.append(ConfigIssue("tracker.jira_cloud.site_url", "must be an HTTPS Jira Cloud site URL"))
                    for req in ("cloud_id", "project_id"):
                        if not isinstance(jc.get(req), str) or not jc.get(req):
                            issues.append(ConfigIssue(f"tracker.jira_cloud.{req}", "must be a non-empty string"))
                    if (pk := jc.get("project_key")) is not None and (not isinstance(pk, str) or not SAFE_IDENTIFIER_RE.fullmatch(pk)):
                        issues.append(ConfigIssue("tracker.jira_cloud.project_key", "must be a safe identifier"))
                    if (it := jc.get("issue_type_id")) is not None and (not isinstance(it, str) or not it):
                        issues.append(ConfigIssue("tracker.jira_cloud.issue_type_id", "must be a non-empty string"))
                    if (jql := jc.get("jql")) is not None and (not isinstance(jql, str) or not jql or len(jql) > 2000 or "\n" in jql or "\r" in jql):
                        issues.append(ConfigIssue("tracker.jira_cloud.jql", "must be a single line <= 2000 chars"))
                    if (scm := jc.get("status_category_map")) is not None:
                        if not isinstance(scm, Mapping):
                            issues.append(ConfigIssue("tracker.jira_cloud.status_category_map", "must be a mapping"))
                        else:
                            for cat, sids in scm.items():
                                if cat not in tracker_contract.LIFECYCLE_CATEGORIES:
                                    issues.append(ConfigIssue(f"tracker.jira_cloud.status_category_map.{cat}", "invalid lifecycle category"))
                                if not isinstance(sids, list) or any(not isinstance(s, str) or not s for s in sids):
                                    issues.append(ConfigIssue(f"tracker.jira_cloud.status_category_map.{cat}", "must be a list of non-empty status ids"))
                    if (fm := jc.get("field_mappings")) is not None:
                        if not isinstance(fm, Mapping):
                            issues.append(ConfigIssue("tracker.jira_cloud.field_mappings", "must be a mapping"))
                        else:
                            for target, src in fm.items():
                                if target not in tracker_contract.SAFE_FIELD_MAPPING_TARGETS or not isinstance(src, str) or not src:
                                    issues.append(ConfigIssue(f"tracker.jira_cloud.field_mappings.{target}", "invalid field mapping"))
                    if (mut := jc.get("mutations")) is not None:
                        if not isinstance(mut, Mapping):
                            issues.append(ConfigIssue("tracker.jira_cloud.mutations", "must be a mapping"))
                        else:
                            issues.extend(ConfigIssue(f"tracker.jira_cloud.mutations.{k}", "unknown mutations key") for k in mut if k not in {"writes_enabled", "allowed_operations", "transitions"})
                            if "writes_enabled" in mut and not isinstance(mut["writes_enabled"], bool):
                                issues.append(ConfigIssue("tracker.jira_cloud.mutations.writes_enabled", "must be true or false"))
                            if (ops := mut.get("allowed_operations")) is not None:
                                if not isinstance(ops, list):
                                    issues.append(ConfigIssue("tracker.jira_cloud.mutations.allowed_operations", "must be a list"))
                                else:
                                    issues.extend(ConfigIssue(f"tracker.jira_cloud.mutations.allowed_operations[{i}]", "unsupported mutation operation") for i, op in enumerate(ops) if op not in tracker_contract.ALLOWED_MUTATION_OPERATIONS)
                            if (tr := mut.get("transitions")) is not None:
                                if not isinstance(tr, Mapping):
                                    issues.append(ConfigIssue("tracker.jira_cloud.mutations.transitions", "must be a mapping"))
                                else:
                                    for cat, tid in tr.items():
                                        if cat not in tracker_contract.LIFECYCLE_CATEGORIES or not isinstance(tid, str) or not re.fullmatch(r"[0-9]{1,32}", tid):
                                            issues.append(ConfigIssue(f"tracker.jira_cloud.mutations.transitions.{cat}", "must map lifecycle category to numeric transition id"))
                    if (sync := jc.get("sync")) is not None:
                        if not isinstance(sync, Mapping):
                            issues.append(ConfigIssue("tracker.jira_cloud.sync", "must be a mapping"))
                        else:
                            issues.extend(ConfigIssue(f"tracker.jira_cloud.sync.{k}", "must be trusted_pr_authors") for k in sync if k != "trusted_pr_authors")
                            if "trusted_pr_authors" in sync:
                                _validate_login_items(sync["trusted_pr_authors"], "tracker.jira_cloud.sync.trusted_pr_authors", issues)
            elif raw_tr.get("jira_cloud") is not None:
                issues.append(ConfigIssue("tracker.jira_cloud", "must be omitted unless tracker.kind is jira_cloud"))

    if (raw_os := config.get("owner_surface")) is not None:
        if not isinstance(raw_os, Mapping):
            issues.append(ConfigIssue("owner_surface", "must be a mapping"))
        else:
            if "lane_runner_builders" in raw_os:
                b = raw_os["lane_runner_builders"]
                if not isinstance(b, list) or not b or any(not isinstance(x, str) or x not in {"codex", "claude", "devin"} for x in b) or len(set(b)) != len(b):
                    issues.append(ConfigIssue("owner_surface.lane_runner_builders", "must select unique local builder lanes"))
            for key in ("dispatch_token_env", "dispatch_token_expires_var", "local_audit_runner_enabled_var", "lane_runner_enabled_var"):
                if key in raw_os and (not isinstance(raw_os[key], str) or not _SAFE_ENV_NAME_RE.fullmatch(raw_os[key])):
                    issues.append(ConfigIssue(f"owner_surface.{key}", "must be a valid environment variable name"))
            if (ol := raw_os.get("owner_login")) not in (None, "") and (not isinstance(ol, str) or (ol.lower() != "todo_owner_login" and not SAFE_GITHUB_LOGIN_RE.fullmatch(ol))):
                issues.append(ConfigIssue("owner_surface.owner_login", "must be a valid GitHub login"))
            for key in ("needs_owner_label", "owner_decision_label", "owner_sitting_label", "gate_override_label", "auto_merge_label", "local_audit_runner_label", "ready_label"):
                if (lv := raw_os.get(key)) not in (None, "") and not _is_safe_label(lv):
                    issues.append(ConfigIssue(f"owner_surface.{key}", "must be a safe label"))
            for key in ("phase_labels", "lane_runner_labels"):
                if key in raw_os:
                    _validate_safe_label_items(raw_os.get(key), f"owner_surface.{key}", issues)
            for key in ("weekly_cron", "gate_health_cron", "builder_dispatch_cron", "lane_runner_cron"):
                if key in raw_os and not _is_safe_cron(raw_os.get(key)):
                    issues.append(ConfigIssue(f"owner_surface.{key}", "must be a single-line 5-field cron expression"))
            raw_lbl, raw_lbls = raw_os.get("local_audit_runner_label"), raw_os.get("local_audit_runner_labels")
            if isinstance(raw_lbl, str) and "," in raw_lbl:
                issues.append(ConfigIssue("owner_surface.local_audit_runner_label", "must not contain commas"))
            if "local_audit_runner_labels" in raw_os and raw_lbls is not None:
                if isinstance(raw_lbls, str):
                    lbl_items = [p.strip() for p in raw_lbls.split(",") if p.strip()]
                    invalid_item = any(not _is_safe_label(x) for x in lbl_items)
                elif isinstance(raw_lbls, list):
                    invalid_item = any(not isinstance(x, str) or not x.strip() or not _is_safe_label(x) or "," in x for x in raw_lbls)
                    lbl_items = [x.strip() for x in raw_lbls] if not invalid_item else []
                else:
                    lbl_items, invalid_item = [], True
                if invalid_item or not lbl_items:
                    issues.append(ConfigIssue("owner_surface.local_audit_runner_labels", "must specify safe comma-free runner labels including 'self-hosted'"))
                elif "self-hosted" not in {x.lower() for x in lbl_items}:
                    issues.append(ConfigIssue("owner_surface.local_audit_runner_labels", "must include 'self-hosted'"))
                elif isinstance(raw_lbl, str) and raw_lbl.strip() and raw_lbl.strip().lower() not in {x.lower() for x in lbl_items}:
                    issues.append(ConfigIssue("owner_surface.local_audit_runner_label", "must match one of owner_surface.local_audit_runner_labels"))
            for key in ("builder_wip_cap", "lane_runner_max_minutes"):
                if key in raw_os:
                    try:
                        val = audit_limits.parse_positive_int(raw_os[key], field_name=f"owner_surface.{key}")
                        if key == "lane_runner_max_minutes" and val > (5 * 24 * 60 - 15):
                            issues.append(ConfigIssue(f"owner_surface.{key}", "exceeds self-hosted Actions job timeout limit"))
                    except ValueError as exc:
                        issues.append(ConfigIssue(f"owner_surface.{key}", str(exc)))
            if "lane_runner_trusted_authors" in raw_os:
                _validate_login_items(raw_os["lane_runner_trusted_authors"], "owner_surface.lane_runner_trusted_authors", issues)


def _validate_builder_identity_and_decisions(config: Mapping[str, Any], issues: list[ConfigIssue]) -> None:
    if config.get("merge_authority_excludes_author") is not None and not isinstance(config.get("merge_authority_excludes_author"), bool):
        issues.append(ConfigIssue("merge_authority_excludes_author", "must be true or false"))
    if (raw_bi := config.get("builder_identity")) is not None:
        if not isinstance(raw_bi, Mapping):
            issues.append(ConfigIssue("builder_identity", "must be a mapping"))
        else:
            for section, values in raw_bi.items():
                sp = f"builder_identity.{section}"
                if section not in _BUILDER_IDENTITY_SECTIONS:
                    issues.append(ConfigIssue(sp, "must be labels, authors, trailers, branch_prefixes, or fix_round_mentions"))
                    continue
                if not isinstance(values, Mapping):
                    issues.append(ConfigIssue(sp, "must be a mapping"))
                    continue
                seen_trailers: dict[str, str] = {}
                for key, val in values.items():
                    ip = f"{sp}.{key}"
                    if section == "fix_round_mentions":
                        if not isinstance(key, str) or not SAFE_IDENTIFIER_RE.fullmatch(key) or not isinstance(val, str) or not val:
                            issues.append(ConfigIssue(ip, "must map safe lane identifier to non-empty mention string"))
                        continue
                    if section == "trailers":
                        m = _BUILDER_TRAILER_KEY_RE.match(key.strip()) if isinstance(key, str) else None
                        tok = re.sub(r"[\s_]+", "-", m.group(1).strip().lower()) if m and m.group(1) else ""
                        if not tok or not _BUILDER_TRAILER_TOKEN_RE.fullmatch(tok):
                            issues.append(ConfigIssue(ip, "must match CODE_MOWER_BUILDER:<token> with alphanumeric/hyphen/underscore token"))
                        if not isinstance(val, str) or not SAFE_IDENTIFIER_RE.fullmatch(val):
                            issues.append(ConfigIssue(ip, "must name a safe lane identifier"))
                        elif tok:
                            norm_lane = vendor_families.normalize_vendor_token(val)
                            target = _BUILDER_TRAILER_LANE_ALIASES.get(norm_lane, norm_lane)
                            if (prev := seen_trailers.get(tok)) is not None and prev != target:
                                issues.append(ConfigIssue(ip, f"conflicts with normalized trailer alias {tok!r} -> {prev!r}"))
                            else:
                                seen_trailers[tok] = target
                        continue
                    if (section == "labels" and not _is_safe_label(str(key))) or (section == "authors" and not SAFE_GITHUB_LOGIN_RE.fullmatch(str(key))) or (section == "branch_prefixes" and not str(key)):
                        issues.append(ConfigIssue(ip, f"invalid {section} key"))
                    if not isinstance(val, str) or not SAFE_IDENTIFIER_RE.fullmatch(val):
                        issues.append(ConfigIssue(ip, "must name a safe lane identifier"))
    if (raw_dec := config.get("decisions")) is not None:
        if not isinstance(raw_dec, Mapping):
            issues.append(ConfigIssue("decisions", "must be a mapping"))
        else:
            for k in raw_dec:
                if k != "authorities":
                    issues.append(ConfigIssue(f"decisions.{k}", "must be authorities"))
            if (auths := raw_dec.get("authorities")) is not None:
                if not isinstance(auths, list):
                    issues.append(ConfigIssue("decisions.authorities", "must be a list"))
                else:
                    for idx, auth in enumerate(auths):
                        if not isinstance(auth, str) or not SAFE_GITHUB_LOGIN_RE.fullmatch(auth):
                            issues.append(ConfigIssue(f"decisions.authorities[{idx}]", "must be a valid GitHub login"))


def _validate_repositories_and_lanes(config: Mapping[str, Any], issues: list[ConfigIssue], *, transports_valid: bool) -> None:
    from .participants import configured_transports
    from .provider_capabilities import lane_transport

    if isinstance(repos := config.get("repositories"), list):
        seen_repos: set[str] = set()
        for idx, repo in enumerate(repos):
            rp = f"repositories[{idx}]"
            if not isinstance(repo, Mapping):
                issues.append(ConfigIssue(rp, "must be a mapping"))
                continue
            slug = repo.get("slug")
            if not isinstance(slug, str) or not slug:
                issues.append(ConfigIssue(f"{rp}.slug", "must be a non-empty string"))
            elif slug.lower() in seen_repos:
                issues.append(ConfigIssue(f"{rp}.slug", f"duplicate repository {slug}"))
            else:
                seen_repos.add(slug.lower())
            if not isinstance(repo.get("default_branch"), str) or not repo.get("default_branch"):
                issues.append(ConfigIssue(f"{rp}.default_branch", "must be a non-empty string"))
            if (dp := repo.get("delivery_policy")) is not None:
                dp_path = f"{rp}.delivery_policy"
                if not isinstance(dp, Mapping):
                    issues.append(ConfigIssue(dp_path, "must be a mapping"))
                else:
                    for k in dp:
                        if k != "branch_template":
                            issues.append(ConfigIssue(f"{dp_path}.{k}", "must be branch_template"))
                    if "branch_template" not in dp:
                        issues.append(ConfigIssue(f"{dp_path}.branch_template", "is required"))
                    else:
                        try:
                            branch_policy.compile_template(dp.get("branch_template"))
                        except branch_policy.BranchPolicyError as exc:
                            issues.append(ConfigIssue(f"{dp_path}.branch_template", str(exc)))

    lanes = config.get("lanes")
    if isinstance(lanes, Mapping):
        all_labels: dict[str, str] = {}
        for lane_id, lane in lanes.items():
            lp = f"lanes.{lane_id}"
            if not isinstance(lane_id, str) or not SAFE_IDENTIFIER_RE.fullmatch(lane_id):
                issues.append(ConfigIssue(lp, "must be a safe identifier"))
            if not isinstance(lane, Mapping):
                issues.append(ConfigIssue(lp, "must be a mapping"))
                continue
            if lane.get("type") not in _ALLOWED_LANE_TYPES:
                issues.append(ConfigIssue(f"{lp}.type", f"must be one of {sorted(_ALLOWED_LANE_TYPES)}"))
            if lane.get("driver") not in _ALLOWED_DRIVERS:
                issues.append(ConfigIssue(f"{lp}.driver", f"must be one of {sorted(_ALLOWED_DRIVERS)}"))
            if not isinstance(lane.get("provider"), str) or not lane.get("provider"):
                issues.append(ConfigIssue(f"{lp}.provider", "must be a non-empty string"))
            if lane.get("informational") and lane.get("merge_authority"):
                issues.append(ConfigIssue(lp, "informational lanes must not also have merge_authority"))
            for id_key in ("trailer_lane", "lane_config"):
                if (id_val := lane.get(id_key)) is not None and (not isinstance(id_val, str) or not SAFE_IDENTIFIER_RE.fullmatch(id_val)):
                    issues.append(ConfigIssue(f"{lp}.{id_key}", "must be a safe identifier"))
            if (sp := lane.get("spend_policy")) is not None and (not isinstance(sp, str) or sp not in _ALLOWED_SPEND_POLICIES):
                issues.append(ConfigIssue(f"{lp}.spend_policy", f"must be one of {sorted(_ALLOWED_SPEND_POLICIES)}"))
            if (te := lane.get("token_env")) is not None:
                if not isinstance(te, list) or any(not isinstance(t, str) or not t for t in te):
                    issues.append(ConfigIssue(f"{lp}.token_env", "must be a list of non-empty strings"))
            if (tea := lane.get("token_env_any")) is not None:
                if not isinstance(tea, list) or any(not isinstance(g, list) or not g or any(not isinstance(t, str) or not t for t in g) for g in tea):
                    issues.append(ConfigIssue(f"{lp}.token_env_any", "must be a list of non-empty token name lists"))
            if lane.get("driver") == "saas_event":
                if not isinstance(lane.get("adapter"), str) or not SAFE_IDENTIFIER_RE.fullmatch(lane["adapter"]):
                    issues.append(ConfigIssue(f"{lp}.adapter", "must be a safe identifier"))
                ev = lane.get("events")
                if not isinstance(ev, list) or not ev or any(e not in _ALLOWED_EVENTS for e in ev):
                    issues.append(ConfigIssue(f"{lp}.events", f"saas_event lanes require events from {sorted(_ALLOWED_EVENTS)}"))
            labels = lane.get("labels")
            if not isinstance(labels, Mapping):
                issues.append(ConfigIssue(f"{lp}.labels", "must be a mapping"))
            else:
                for lk in ("needs", "done", "blocked"):
                    lbl = labels.get(lk)
                    if not _is_safe_label(lbl):
                        issues.append(ConfigIssue(f"{lp}.labels.{lk}", "must be a safe non-empty label"))
                    else:
                        owner = all_labels.setdefault(lbl, f"{lane_id}.{lk}")
                        if owner != f"{lane_id}.{lk}":
                            issues.append(ConfigIssue(f"{lp}.labels.{lk}", f"duplicates {owner}"))
            if (rh := lane.get("review_hygiene")) is not None:
                if not isinstance(rh, Mapping):
                    issues.append(ConfigIssue(f"{lp}.review_hygiene", "must be a mapping"))
                elif rh:
                    if not _is_safe_workflow_path(rh.get("workflow")):
                        issues.append(ConfigIssue(f"{lp}.review_hygiene.workflow", "must be a safe direct .github/workflows/*.yml path"))
                    if rh.get("token_env") is not None and (not isinstance(rh["token_env"], str) or not rh["token_env"]):
                        issues.append(ConfigIssue(f"{lp}.review_hygiene.token_env", "must be a non-empty string"))
            try:
                lane_transport(lane_id, lane, config=config)
            except ConfigError as exc:
                issues.append(ConfigIssue(lp, str(exc)))

    if "profiles" in config:
        profiles = config["profiles"]
        if not isinstance(profiles, Mapping):
            issues.append(ConfigIssue("profiles", "must be a mapping"))
        else:
            for profile_id, prof in profiles.items():
                pp = f"profiles.{profile_id}"
                if transports_valid:
                    try:
                        configured_transports(config, profile=profile_id)
                    except ConfigError as exc:
                        issues.append(ConfigIssue(pp, str(exc)))
                if not isinstance(prof, Mapping):
                    issues.append(ConfigIssue(pp, "must be a mapping"))
                    continue
                if not isinstance(prof.get("description"), str) or not prof.get("description"):
                    issues.append(ConfigIssue(f"{pp}.description", "must be a non-empty string"))
                if not isinstance(p_lanes := prof.get("lanes"), list):
                    issues.append(ConfigIssue(f"{pp}.lanes", "must be a list"))
                elif isinstance(lanes, Mapping):
                    for idx, lid in enumerate(p_lanes):
                        if not isinstance(lid, str) or not lid:
                            issues.append(ConfigIssue(f"{pp}.lanes[{idx}]", "must be a non-empty string"))
                        elif lid not in lanes:
                            issues.append(ConfigIssue(f"{pp}.lanes", f"unknown lane {lid!r}"))


def validate_config(config: Mapping[str, Any]) -> list[ConfigIssue]:
    """Validate a raw Policy Spec v2 mapping or compiled runtime policy config."""
    if not isinstance(config, Mapping):
        return [ConfigIssue("", "top-level config must be a mapping")]
    ver = config.get("version")
    if type(ver) in {int, str} and ver in {2, "2"} and not isinstance(config.get("lanes"), Mapping):
        policy_spec = _import_policy_spec()
        try:
            policy_spec.parse_policy_spec(config)
            return []
        except (ConfigError, ValueError) as exc:
            return [ConfigIssue("policy", str(exc))]

    issues: list[ConfigIssue] = []
    if type(ver) not in {int, str} or ver not in {1, "1"}:
        issues.append(ConfigIssue("version", "must be 1"))
    project = config.get("project")
    if not isinstance(project, Mapping) or not isinstance(project.get("name"), str) or not project.get("name") or not isinstance(project.get("state_dir"), str) or not project.get("state_dir"):
        issues.append(ConfigIssue("project", "must specify non-empty name and state_dir"))
    if not isinstance(config.get("repositories"), list):
        issues.append(ConfigIssue("repositories", "must be a list"))
    if not isinstance(config.get("lanes"), Mapping):
        issues.append(ConfigIssue("lanes", "must be a mapping"))
    from .participants import configured_participants, configured_transports

    for fn in (lambda: configured_participants(config), lambda: configured_transports(config, profile=None)):
        try:
            fn()
        except ConfigError as exc:
            issues.append(ConfigIssue("session_defaults", str(exc)))
    transports_valid = not any(i.path == "session_defaults" for i in issues)

    _validate_builder_identity_and_decisions(config, issues)
    _validate_tracker_and_owner_surface(config, issues)

    try:
        context_contract.normalize_policy(config.get("context"))
    except context_contract.ContextError as exc:
        issues.append(ConfigIssue("context", str(exc)))

    raw_audit = config.get("audit")
    if raw_audit is not None:
        if not isinstance(raw_audit, Mapping):
            issues.append(ConfigIssue("audit", "must be a mapping"))
        else:
            for key in raw_audit:
                if key not in ALLOWED_AUDIT_KEYS:
                    issues.append(ConfigIssue(f"audit.{key}", "must be one of " + ", ".join(sorted(ALLOWED_AUDIT_KEYS))))
            for key, check in (
                ("blocker_severities", lambda: configured_blocker_severities({"audit": raw_audit})),
                ("docs_only_severities", lambda: configured_docs_only_severities({"audit": raw_audit})),
                ("effort", lambda: configured_audit_effort({"audit": raw_audit})),
                ("p2_round_limit", lambda: parse_p2_round_limit(raw_audit.get("p2_round_limit"))),
                ("p2_limit_require_owner", lambda: parse_p2_limit_require_owner(raw_audit.get("p2_limit_require_owner"))),
                ("p2_followup_issue", lambda: parse_p2_followup_issue(raw_audit.get("p2_followup_issue"))),
                ("protected_paths", lambda: parse_protected_paths(raw_audit.get("protected_paths"))),
                ("policy_profile", lambda: policy_profiles.resolve_policy_profile(raw_audit["policy_profile"]) if isinstance(raw_audit.get("policy_profile"), str) else (_ for _ in ()).throw(ValueError(f"must be a string naming one of {', '.join(policy_profiles.POLICY_PROFILE_NAMES)}"))),
                ("budget_usd", lambda: audit_limits.parse_budget_usd(raw_audit.get("budget_usd"), field_name="audit.budget_usd")),
                ("max_diff_bytes", lambda: audit_limits.parse_positive_int(raw_audit.get("max_diff_bytes"), field_name="audit.max_diff_bytes")),
                ("max_diff_hard_limit_bytes", lambda: audit_limits.parse_positive_int(raw_audit.get("max_diff_hard_limit_bytes"), field_name="audit.max_diff_hard_limit_bytes")),
                ("max_pr_lines", lambda: audit_limits.parse_positive_int(raw_audit.get("max_pr_lines"), field_name="audit.max_pr_lines")),
            ):
                if key in raw_audit:
                    try:
                        check()
                    except ValueError as exc:
                        issues.append(ConfigIssue(f"audit.{key}", str(exc)))
            try:
                audit_limits.audit_limits_from_config(config)
            except ValueError as exc:
                issues.append(ConfigIssue("audit", str(exc)))

    if (raw_pub := config.get("publication")) is not None:
        if not isinstance(raw_pub, Mapping):
            issues.append(ConfigIssue("publication", "must be a mapping"))
        else:
            issues.extend(ConfigIssue(f"publication.{k}", "must be include_structured_findings") for k in raw_pub if k not in ALLOWED_PUBLICATION_KEYS)
            if "include_structured_findings" in raw_pub and not isinstance(raw_pub.get("include_structured_findings"), bool):
                issues.append(ConfigIssue("publication.include_structured_findings", "must be true or false"))

    for section, fn in (("gate", gate_publisher_from_config), ("gate", gate_ci_required_from_config), ("steward", steward_settings_from_config), ("branch_protection", branch_protection_from_config)):
        if section in config:
            try:
                fn(config)
            except ValueError as exc:
                if not any(i.path == section and i.message == str(exc) for i in issues):
                    issues.append(ConfigIssue(section, str(exc)))

    _validate_repositories_and_lanes(config, issues, transports_valid=transports_valid)
    return issues


def _format_issues(issues: Iterable[ConfigIssue]) -> str:
    return "\n".join(f"- {issue.path}: {issue.message}" for issue in issues)


def _render_config_plan(cfg: Mapping[str, Any], *, target: Path, fmt: str) -> RenderedPlan:
    from .provider_capabilities import normalize_config

    normalized = normalize_config(cfg)
    project = normalized.get("project") if isinstance(normalized.get("project"), Mapping) else {}
    repos = normalized.get("repositories") if isinstance(normalized.get("repositories"), list) else []
    lanes = normalized.get("lanes") if isinstance(normalized.get("lanes"), Mapping) else {}
    profiles = normalized.get("profiles") if isinstance(normalized.get("profiles"), Mapping) else {}
    labels: list[str] = []
    secrets: set[str] = set()
    workflows: list[dict[str, str]] = []
    lane_data: dict[str, Any] = {}
    for lid, lane in lanes.items():
        if not isinstance(lane, Mapping):
            continue
        lbls = lane.get("labels") if isinstance(lane.get("labels"), Mapping) else {}
        labels.extend(str(lbls[k]) for k in ("needs", "done", "blocked") if k in lbls)
        secrets.update(t for t in (lane.get("token_env") or ()) if isinstance(t, str) and t and t != "GITHUB_TOKEN")
        for grp in lane.get("token_env_any") or ():
            if isinstance(grp, list) and (alts := [t for t in grp if isinstance(t, str) and t and t != "GITHUB_TOKEN"]):
                secrets.add(" or ".join(alts))
        if isinstance(rh := lane.get("review_hygiene"), Mapping) and isinstance(rt := rh.get("token_env"), str) and rt and rt != "GITHUB_TOKEN":
            secrets.add(rt)
        workflows.append({"lane": str(lid), "kind": "cloud_gate" if gate_publisher_from_config(normalized) == "cloud_app" else str(lane.get("driver", "custom"))})
        flags = [f for f, on in (("merge-authority", lane.get("merge_authority")), ("informational", lane.get("informational")), ("opt-in", lane.get("enabled_by_default") is False)) if on]
        if isinstance(tp := lane.get("trigger_policy"), str) and (tp_clean := tp.strip()) and tp_clean != "label":
            flags.append(f"trigger={tp_clean}")
        lane_data[str(lid)] = {"driver": lane.get("driver", ""), "provider": lane.get("provider", ""), "labels": dict(lbls), "flags": ", ".join(flags) or "standard", **{k: lane[k] for k in ("product", "transport", "capabilities") if k in lane}}
    data = {
        "config": str(target),
        "format": fmt,
        "gate_publisher": gate_publisher_from_config(normalized),
        "project": project.get("name", ""),
        "state_dir": project.get("state_dir", ""),
        "repositories": list(repos),
        "lanes": lane_data,
        "labels": sorted(set(labels)),
        "required_secrets": sorted(secrets),
        "workflows": workflows,
        "profiles": {str(pid): {"description": p.get("description", ""), "lanes": p.get("lanes", [])} for pid, p in profiles.items() if isinstance(p, Mapping)},
    }
    lines = [f"Code Mower config plan ({fmt}: {target})", f"Project: {data['project']}", f"Gate publisher: {data['gate_publisher']}", "Lanes:"]
    lines.extend(f"- {lid}: {info['driver']} provider={info['provider']} [{info['flags']}]" for lid, info in lane_data.items())
    return RenderedPlan(text="\n".join(lines) + "\n", data=data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", nargs="?", default=None)
    parser.add_argument("--json", action="store_true", help="emit config plan as JSON")
    parser.add_argument("--validate-only", action="store_true", help="only validate the config")
    args = parser.parse_args(argv)

    try:
        cwd = Path.cwd()
        if args.config is None:
            resolved_target = resolve_repo_config_path(cwd)
            if resolved_target != cwd / POLICY_SPEC_REL_PATH:
                raise ConfigError(f"legacy {LEGACY_CONFIG_REL_PATH} is unsupported in v4.0; migrate to {POLICY_SPEC_REL_PATH}")
            cfg, target, fmt = load_repo_config_with_source(cwd, config_path=resolved_target)
        else:
            cfg, target, fmt = load_repo_config_with_source(cwd, config_path=Path(args.config))
        issues = validate_config(cfg)
        if issues:
            print(_format_issues(issues), file=sys.stderr)
            return 1
        if args.validate_only:
            print("Code Mower config OK")
            return 0
        plan = _render_config_plan(cfg, target=target, fmt=fmt)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(plan.data, indent=2, sort_keys=True))
    else:
        print(plan.text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
