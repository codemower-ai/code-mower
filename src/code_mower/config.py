#!/usr/bin/env python3
"""Validate and render a dry-run plan for a Code Mower config.

This is intentionally dependency-free. It supports the documented
`code-mower.example.yml` subset so the reference repos can prove the
configuration contract before the OSS package chooses a full YAML dependency.
"""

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
    import policy_profiles  # type: ignore
    import tracker_contract  # type: ignore
    import context_contract  # type: ignore
    import branch_policy  # type: ignore
    import vendor_families  # type: ignore
else:  # pragma: no cover - exercised after package extraction.
    from . import audit_limits
    from . import policy_profiles
    from . import tracker_contract
    from . import context_contract
    from . import branch_policy
    from . import vendor_families


ALLOWED_LANE_TYPES = {"audit", "review"}
ALLOWED_DRIVERS = {"local_cli", "manual", "hosted_bridge", "saas_event", "api_model"}
ALLOWED_EVENTS = {"issue_comment", "pull_request_review", "check_run"}
ALLOWED_SPEND_POLICIES = {"none", "local", "included", "paid"}
ALLOWED_AUDIT_KEYS = {"budget_usd", "max_diff_bytes", "max_diff_hard_limit_bytes", "max_pr_lines", "policy_profile", "blocker_severities", "docs_only_severities", "effort", "p2_round_limit", "p2_limit_require_owner", "p2_followup_issue", "protected_paths"}
DEFAULT_P2_ROUND_LIMIT, DEFAULT_P2_LIMIT_REQUIRE_OWNER, DEFAULT_P2_FOLLOWUP_ISSUE = 4, False, "auto"
DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (".github/workflows/", "code-mower.yml", "CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS", ".code-mower/")
_POSITIVE_INT_STR_RE = re.compile(r"^[1-9][0-9]*$")
ALL_SEVERITIES, VALID_BLOCKER_SEVERITIES, DEFAULT_BLOCKER_SEVERITIES = ("P0", "P1", "P2", "P3"), ("P0", "P1", "P2"), ("P0", "P1", "P2")
MANDATORY_BLOCKER_SEVERITIES, MAX_TRUSTED_CONFIG_BYTES = frozenset({"P0", "P1"}), 128 * 1024
ALLOWED_PUBLICATION_KEYS = {"include_structured_findings"}
ALLOWED_STEWARD_KEYS = frozenset({"auto_update_branch", "surface_ci_failures"})
ALLOWED_GATE_KEYS, ALLOWED_GATE_PUBLISHERS, DEFAULT_GATE_PUBLISHER = frozenset({"publisher"}), frozenset({"actions", "cloud_app"}), "actions"
ALLOWED_BRANCH_PROTECTION_KEYS = frozenset({"enabled", "strict", "require_pr", "required_approvals", "required_checks", "require_gate"})
ALLOWED_BRANCH_PROTECTION_STAGES = ("auto", "ci", "gate")
_APPROVALS_STR_RE = re.compile(r"^[0-6]$")
BUILDER_IDENTITY_SECTIONS = {
    "labels",
    "authors",
    "trailers",
    "branch_prefixes",
    "fix_round_mentions",
}
_BUILDER_TRAILER_KEY_RE = re.compile(r"^CODE_MOWER_BUILDER\s*:\s*(.*?)\s*$", re.IGNORECASE)
_BUILDER_TRAILER_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_BUILDER_TRAILER_LANE_ALIASES = {**dict(vendor_families.LANE_AUTHOR_ALIASES), "grok_build": "cursor", "claude_audit": "claude", "devin_cli": "devin"}
DEFAULT_FIX_ROUND_MENTIONS: Mapping[str, str] = {"cursor": "@cursor", "grok-build": vendor_families.GROK_BUILD_FIX_ROUND_MENTIONS[0]}
SELF_HOSTED_ACTIONS_JOB_TIMEOUT_MAX_MINUTES = 5 * 24 * 60
LANE_MAC_RUNNER_TIMEOUT_GRACE_MINUTES = 15
LANE_MAC_RUNNER_MAX_MINUTES_LIMIT = (
    SELF_HOSTED_ACTIONS_JOB_TIMEOUT_MAX_MINUTES - LANE_MAC_RUNNER_TIMEOUT_GRACE_MINUTES
)
SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
SAFE_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SAFE_WORKFLOW_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*\.ya?ml$")
SAFE_GITHUB_LOGIN_RE = re.compile(
    r"^(?!-)(?!.*--)[A-Za-z0-9-]{1,39}(?<!-)(?:\[bot\])?$"
)
SAFE_CRON_FIELD_RE = re.compile(r"^[A-Za-z0-9*/,-]+$")
UNSAFE_GENERATED_LABEL_CHARS = frozenset({"'", '"', "$", "`", "\n", "\r"})
GENERATED_WORKFLOW_BY_DRIVER = {
    "api_model": "trailer-comment labeler + API/model runner",
    "hosted_bridge": "hosted bridge + trailer-comment labeler",
    "local_cli": "local CLI runner + trailer-comment labeler",
    "manual": "manual review state machine",
    "saas_event": "SaaS reviewer event labeler",
}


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


POLICY_SPEC_REL_PATH, LEGACY_CONFIG_REL_PATH = ".code-mower/policy.yml", "code-mower.yml"


def resolve_repo_config_path(repo_root: Path | str = ".") -> Path:
    """Resolve `.code-mower/policy.yml` or legacy `code-mower.yml`, failing closed if ambiguous or escaping repo root."""
    root = Path(repo_root)
    policy_path, legacy_path = root / POLICY_SPEC_REL_PATH, root / LEGACY_CONFIG_REL_PATH
    has_policy, has_legacy = (policy_path.exists() or policy_path.is_symlink()), (legacy_path.exists() or legacy_path.is_symlink())
    if has_policy and has_legacy: raise ConfigError(f"ambiguous repo configuration: both {POLICY_SPEC_REL_PATH} and {LEGACY_CONFIG_REL_PATH} exist; remove one or pass --config explicitly")  # noqa: E701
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
    """Load `.code-mower/policy.yml` (compiled to internal config) or legacy `code-mower.yml`."""
    policy_spec = _import_policy_spec()
    target = Path(config_path) if config_path is not None else resolve_repo_config_path(repo_root)
    raw = policy_spec._parse_strict_yaml(policy_spec._read_bounded_file(target, label=str(target)), label=str(target))
    if not isinstance(raw, Mapping): raise ConfigError("top-level config must be a mapping")  # noqa: E701
    if (target.name == "policy.yml" and (target.parent.name == ".code-mower" or target.resolve().parent.name == ".code-mower")) or policy_spec._is_v2_version(raw.get("version")):
        return policy_spec.compile_policy_spec_to_config(policy_spec.parse_policy_spec(raw)), target, "policy_v2"
    _assert_v1_or_omitted_version(raw)
    return raw, target, "config_v1"


def load_repo_config(repo_root: Path | str = ".", *, config_path: Path | str | None = None) -> Mapping[str, Any]:
    """Load repository policy/config mapping from `.code-mower/policy.yml` or `code-mower.yml`."""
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


_DOCS_ONLY_ROOT_FILES = frozenset({"LICENSE", "NOTICE"})
_GIT_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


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
    # _YamlSubsetParser returns unquoted YAML integers as canonical decimal strings.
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


def parse_trusted_config_blob_size(listing: str, *, expected_path: str = LEGACY_CONFIG_REL_PATH, max_bytes: int = MAX_TRUSTED_CONFIG_BYTES) -> int | None:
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
    policy_spec = _import_policy_spec()
    lines = [ln for ln in str(run_git(local_repo, ["ls-tree", "-l", "--full-tree", trusted_ref, "--", LEGACY_CONFIG_REL_PATH, POLICY_SPEC_REL_PATH]) or "").splitlines() if ln.strip()]
    if not lines: return None, None  # noqa: E701
    if len(lines) > 1: raise ConfigError("ambiguous base config")  # noqa: E701
    rel = POLICY_SPEC_REL_PATH if lines[0].endswith(f"\t{POLICY_SPEC_REL_PATH}") else LEGACY_CONFIG_REL_PATH
    if parse_trusted_config_blob_size(lines[0], expected_path=rel, max_bytes=max_bytes) is None: return None, None  # noqa: E701
    raw_text = str(run_git(local_repo, ["show", f"{trusted_ref}:{rel}"]) or "")
    if len(raw_text.encode("utf-8")) > max_bytes: raise ConfigError(f"repository {rel} exceeds maximum config size")  # noqa: E701
    raw = policy_spec._parse_strict_yaml(raw_text, label=rel)
    if not isinstance(raw, Mapping): raise ConfigError("top-level config must be a mapping")  # noqa: E701
    if rel == POLICY_SPEC_REL_PATH or policy_spec._is_v2_version(raw.get("version")):
        return policy_spec.compile_policy_spec_to_config(policy_spec.parse_policy_spec(raw)), rel
    _assert_v1_or_omitted_version(raw)
    return raw, rel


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


def _as_mapping(value: Any, path: str, issues: list[ConfigIssue]) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    issues.append(ConfigIssue(path, "must be a mapping"))
    return {}


def _as_sequence(value: Any, path: str, issues: list[ConfigIssue]) -> tuple[Any, ...]:
    if isinstance(value, list):
        return tuple(value)
    issues.append(ConfigIssue(path, "must be a list"))
    return ()


def _require_string(value: Any, path: str, issues: list[ConfigIssue]) -> str | None:
    if isinstance(value, str) and value:
        return value
    issues.append(ConfigIssue(path, "must be a non-empty string"))
    return None


def _require_identifier(value: Any, path: str, issues: list[ConfigIssue]) -> str | None:
    text = _require_string(value, path, issues)
    if text is None:
        return None
    if not SAFE_IDENTIFIER_RE.fullmatch(text):
        issues.append(
            ConfigIssue(
                path,
                "must match [A-Za-z0-9][A-Za-z0-9_-]* for generated file safety",
            )
        )
        return None
    return text


def _require_env_name(value: Any, path: str, issues: list[ConfigIssue]) -> str | None:
    text = _require_string(value, path, issues)
    if text is None:
        return None
    if not SAFE_ENV_NAME_RE.fullmatch(text):
        issues.append(
            ConfigIssue(
                path,
                "must match [A-Za-z_][A-Za-z0-9_]* for generated workflow safety",
            )
        )
        return None
    return text


def _require_safe_label(value: Any, path: str, issues: list[ConfigIssue]) -> str | None:
    text = _require_string(value, path, issues)
    if text is None:
        return None
    if any(char in UNSAFE_GENERATED_LABEL_CHARS for char in text):
        issues.append(
            ConfigIssue(
                path,
                "must not contain quotes, $, backticks, or newlines for generated shell safety",
            )
        )
        return None
    return text


def _require_cron_expression(
    value: Any,
    path: str,
    issues: list[ConfigIssue],
) -> str | None:
    text = _require_string(value, path, issues)
    if text is None:
        return None
    fields = text.split()
    if (
        text != text.strip()
        or "\n" in text
        or "\r" in text
        or len(fields) != 5
        or any(not SAFE_CRON_FIELD_RE.fullmatch(field) for field in fields)
    ):
        issues.append(
            ConfigIssue(
                path,
                "must be a single-line 5-field cron expression using only "
                "alphanumerics, *, /, commas, and hyphens",
            )
        )
        return None
    return text


def _validate_safe_label_items(
    value: Any,
    path: str,
    issues: list[ConfigIssue],
) -> None:
    if value is None or value == "":
        return
    if isinstance(value, str):
        for index, item in enumerate(part.strip() for part in value.split(",")):
            if item:
                _require_safe_label(item, f"{path}[{index}]", issues)
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _require_safe_label(item, f"{path}[{index}]", issues)
        return
    issues.append(ConfigIssue(path, "must be a string or list of strings"))


def _require_github_login(
    value: Any,
    path: str,
    issues: list[ConfigIssue],
    *,
    allow_owner_placeholder: bool = False,
) -> str | None:
    text = _require_string(value, path, issues)
    if text is None:
        return None
    if allow_owner_placeholder and text.lower() == "todo_owner_login":
        return text
    if not SAFE_GITHUB_LOGIN_RE.fullmatch(text):
        issues.append(
            ConfigIssue(
                path,
                "must be a GitHub login using alphanumerics or single hyphens, "
                "optionally ending in [bot]",
            )
        )
        return None
    return text


def _validate_github_login_items(
    value: Any,
    path: str,
    issues: list[ConfigIssue],
) -> None:
    if value is None or value == "":
        return
    if isinstance(value, str):
        for index, item in enumerate(part.strip() for part in value.split(",")):
            if item:
                _require_github_login(item, f"{path}[{index}]", issues)
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _require_github_login(item, f"{path}[{index}]", issues)
        return
    issues.append(ConfigIssue(path, "must be a string or list of strings"))


def _require_workflow_path(value: Any, path: str, issues: list[ConfigIssue]) -> str | None:
    text = _require_string(value, path, issues)
    if text is None:
        return None
    parts = text.split("/")
    valid = (
        len(parts) == 3
        and parts[0] == ".github"
        and parts[1] == "workflows"
        and "\\" not in text
        and all(part not in {"", ".", ".."} for part in parts)
        and SAFE_WORKFLOW_FILENAME_RE.fullmatch(parts[2]) is not None
    )
    if not valid:
        issues.append(
            ConfigIssue(
                path,
                "must be a safe direct .github/workflows/*.yml path",
            )
        )
        return None
    return text


def _token_env_any_groups(lane: Mapping[str, Any]) -> tuple[tuple[str, ...], ...]:
    groups: list[tuple[str, ...]] = []
    raw_groups = lane.get("token_env_any", []) or []
    if not isinstance(raw_groups, list):
        return ()
    for group in raw_groups:
        if not isinstance(group, list):
            continue
        names = tuple(str(name) for name in group if isinstance(name, str) and name)
        if names:
            groups.append(names)
    return tuple(groups)


def required_secret_entries_for_lane(lane: Mapping[str, Any]) -> tuple[str, ...]:
    secrets: list[str] = []
    seen: set[str] = set()

    def add(secret: str) -> None:
        if not secret or secret == "GITHUB_TOKEN" or secret in seen:
            return
        seen.add(secret)
        secrets.append(secret)

    for token in lane.get("token_env", []) or []:
        if isinstance(token, str):
            add(token)
    for group in _token_env_any_groups(lane):
        alternatives = [token for token in group if token != "GITHUB_TOKEN"]
        if alternatives:
            add(" or ".join(alternatives))
    review_hygiene = lane.get("review_hygiene")
    if isinstance(review_hygiene, Mapping):
        token = review_hygiene.get("token_env")
        if isinstance(token, str):
            add(token)
    return tuple(secrets)


def _validate_tracker_jira_cloud(
    jira_cloud: Any,
    issues: list[ConfigIssue],
) -> None:
    path = "tracker.jira_cloud"
    jira_map = _as_mapping(jira_cloud, path, issues)
    site_url = _require_string(jira_map.get("site_url"), f"{path}.site_url", issues)
    if site_url is not None and not site_url.startswith("https://"):
        issues.append(ConfigIssue(f"{path}.site_url", "must be an HTTPS Jira Cloud site URL"))
    _require_string(jira_map.get("cloud_id"), f"{path}.cloud_id", issues)
    _require_string(jira_map.get("project_id"), f"{path}.project_id", issues)
    if jira_map.get("project_key") is not None:
        _require_identifier(jira_map.get("project_key"), f"{path}.project_key", issues)
    if jira_map.get("issue_type_id") is not None:
        _require_string(jira_map.get("issue_type_id"), f"{path}.issue_type_id", issues)
    if jira_map.get("jql") is not None:
        jql = _require_string(jira_map.get("jql"), f"{path}.jql", issues)
        if jql is not None and (len(jql) > 2000 or "\n" in jql or "\r" in jql):
            issues.append(ConfigIssue(f"{path}.jql", "must be a single line of at most 2000 characters"))

    status_category_map = jira_map.get("status_category_map")
    if status_category_map is not None:
        category_path = f"{path}.status_category_map"
        for category, status_ids in _as_mapping(status_category_map, category_path, issues).items():
            if category not in tracker_contract.LIFECYCLE_CATEGORIES:
                issues.append(
                    ConfigIssue(
                        f"{category_path}.{category}",
                        f"must be one of {sorted(tracker_contract.LIFECYCLE_CATEGORIES)}",
                    )
                )
            for index, status_id in enumerate(
                _as_sequence(status_ids, f"{category_path}.{category}", issues)
            ):
                if not isinstance(status_id, str) or not status_id:
                    issues.append(
                        ConfigIssue(
                            f"{category_path}.{category}[{index}]",
                            "must be a non-empty string status id",
                        )
                    )

    field_mappings = jira_map.get("field_mappings")
    if field_mappings is not None:
        mapping_path = f"{path}.field_mappings"
        for target, source_field_id in _as_mapping(field_mappings, mapping_path, issues).items():
            if target not in tracker_contract.SAFE_FIELD_MAPPING_TARGETS:
                issues.append(
                    ConfigIssue(
                        f"{mapping_path}.{target}",
                        "must map to a safe normalized contract field: "
                        f"{sorted(tracker_contract.SAFE_FIELD_MAPPING_TARGETS)}",
                    )
                )
            _require_string(source_field_id, f"{mapping_path}.{target}", issues)

    mutations = jira_map.get("mutations")
    if mutations is not None:
        mutation_path = f"{path}.mutations"
        mutation_map = _as_mapping(mutations, mutation_path, issues)
        extra_mutation_keys = set(mutation_map) - {
            "writes_enabled",
            "allowed_operations",
            "transitions",
        }
        for key in extra_mutation_keys:
            issues.append(
                ConfigIssue(
                    f"{mutation_path}.{key}",
                    "must be writes_enabled, allowed_operations, or transitions",
                )
            )
        if "writes_enabled" in mutation_map and not isinstance(
            mutation_map.get("writes_enabled"), bool
        ):
            issues.append(ConfigIssue(f"{mutation_path}.writes_enabled", "must be true or false"))
        allowed_operations = mutation_map.get("allowed_operations")
        if allowed_operations is not None:
            for index, operation in enumerate(
                _as_sequence(allowed_operations, f"{mutation_path}.allowed_operations", issues)
            ):
                if operation not in tracker_contract.ALLOWED_MUTATION_OPERATIONS:
                    issues.append(
                        ConfigIssue(
                            f"{mutation_path}.allowed_operations[{index}]",
                            "must be one of "
                            f"{sorted(tracker_contract.ALLOWED_MUTATION_OPERATIONS)}",
                        )
                    )
        transitions = mutation_map.get("transitions")
        if transitions is not None:
            # Write transitions are configured by immutable transition id and
            # re-verified against the live issue before any apply.
            transition_path = f"{mutation_path}.transitions"
            for category, transition_id in _as_mapping(
                transitions, transition_path, issues
            ).items():
                if category not in tracker_contract.LIFECYCLE_CATEGORIES:
                    issues.append(
                        ConfigIssue(
                            f"{transition_path}.{category}",
                            "must be one of "
                            f"{sorted(tracker_contract.LIFECYCLE_CATEGORIES)}",
                        )
                    )
                    continue
                if not isinstance(transition_id, str) or not re.fullmatch(
                    r"[0-9]{1,32}", transition_id
                ):
                    issues.append(
                        ConfigIssue(
                            f"{transition_path}.{category}",
                            "must be a numeric Jira transition id string",
                        )
                    )

    sync = jira_map.get("sync")
    if sync is not None:
        sync_path = f"{path}.sync"
        sync_map = _as_mapping(sync, sync_path, issues)
        for key in set(sync_map) - {"trusted_pr_authors"}:
            issues.append(
                ConfigIssue(
                    f"{sync_path}.{key}",
                    "must be trusted_pr_authors",
                )
            )
        if "trusted_pr_authors" in sync_map:
            _validate_github_login_items(
                sync_map.get("trusted_pr_authors"),
                f"{sync_path}.trusted_pr_authors",
                issues,
            )

    extra_keys = set(jira_map) - {
        "site_url",
        "cloud_id",
        "project_id",
        "project_key",
        "issue_type_id",
        "jql",
        "status_category_map",
        "field_mappings",
        "mutations",
        "sync",
    }
    for key in extra_keys:
        issues.append(ConfigIssue(f"{path}.{key}", "unknown tracker.jira_cloud configuration key"))


def _validate_tracker(tracker: Any, issues: list[ConfigIssue]) -> None:
    if tracker is None:
        return
    tracker_map = _as_mapping(tracker, "tracker", issues)
    extra_keys = set(tracker_map) - {"kind", "jira_cloud"}
    for key in extra_keys:
        issues.append(ConfigIssue(f"tracker.{key}", "unknown tracker configuration key"))

    kind = tracker_map.get("kind", "github")
    if kind not in tracker_contract.TRACKER_KINDS:
        issues.append(
            ConfigIssue("tracker.kind", f"must be one of {sorted(tracker_contract.TRACKER_KINDS)}")
        )
        return

    jira_cloud = tracker_map.get("jira_cloud")
    if kind == "jira_cloud":
        if jira_cloud is None:
            issues.append(
                ConfigIssue(
                    "tracker.jira_cloud",
                    "jira_cloud kind requires a tracker.jira_cloud block",
                )
            )
        else:
            _validate_tracker_jira_cloud(jira_cloud, issues)
    elif jira_cloud is not None:
        issues.append(
            ConfigIssue("tracker.jira_cloud", "must be omitted unless tracker.kind is jira_cloud")
        )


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

def gate_publisher_from_config(config: Mapping[str, Any] | None) -> str:
    if config is None or (isinstance(config, Mapping) and (raw_gate := config.get("gate")) is None):
        return DEFAULT_GATE_PUBLISHER
    if not isinstance(config, Mapping) or not isinstance(raw_gate, Mapping):
        raise ValueError("config and gate must be mappings")
    if extra := sorted(set(raw_gate) - ALLOWED_GATE_KEYS):
        raise ValueError(f"gate.{extra[0]} must be publisher")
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


def _validate_delivery_policy(value: Any, path: str, issues: list[ConfigIssue]) -> None:
    policy_map = _as_mapping(value, path, issues)
    for key in policy_map:
        if key != "branch_template":
            issues.append(ConfigIssue(f"{path}.{key}", "must be branch_template"))
    if "branch_template" not in policy_map:
        issues.append(ConfigIssue(f"{path}.branch_template", "is required"))
        return
    try:
        branch_policy.compile_template(policy_map.get("branch_template"))
    except branch_policy.BranchPolicyError as exc:
        issues.append(ConfigIssue(f"{path}.branch_template", str(exc)))


def validate_config(config: Mapping[str, Any]) -> list[ConfigIssue]:
    issues: list[ConfigIssue] = []
    from .participants import configured_participants, configured_transports
    from .provider_capabilities import lane_transport
    try:
        configured_participants(config)
    except ConfigError as exc:
        issues.append(ConfigIssue("session_defaults", str(exc)))
    try:
        configured_transports(config, profile=None)
        transports_valid = True
    except ConfigError as exc:
        issues.append(ConfigIssue("session_defaults", str(exc)))
        transports_valid = False
    if type(config.get("version")) not in {int, str} or config.get("version") not in {1, "1"}:
        issues.append(ConfigIssue("version", "must be 1"))

    project = _as_mapping(config.get("project"), "project", issues)
    _require_string(project.get("name"), "project.name", issues)
    _require_string(project.get("state_dir"), "project.state_dir", issues)

    seen_repos: set[str] = set()
    for index, repo in enumerate(_as_sequence(config.get("repositories"), "repositories", issues)):
        path = f"repositories[{index}]"
        repo_map = _as_mapping(repo, path, issues)
        slug = _require_string(repo_map.get("slug"), f"{path}.slug", issues)
        _require_string(repo_map.get("default_branch"), f"{path}.default_branch", issues)
        # Policy lookup compares slugs case-insensitively, so duplicates must too.
        if slug and slug.lower() in seen_repos:
            issues.append(ConfigIssue(f"{path}.slug", f"duplicate repository {slug}"))
        if slug:
            seen_repos.add(slug.lower())
        if repo_map.get("delivery_policy") is not None:
            _validate_delivery_policy(
                repo_map.get("delivery_policy"), f"{path}.delivery_policy", issues
            )

    lanes = _as_mapping(config.get("lanes"), "lanes", issues)
    if (
        config.get("merge_authority_excludes_author") is not None
        and not isinstance(config.get("merge_authority_excludes_author"), bool)
    ):
        issues.append(
            ConfigIssue("merge_authority_excludes_author", "must be true or false")
        )
    builder_identity = config.get("builder_identity")
    if builder_identity is not None:
        identity_map = _as_mapping(builder_identity, "builder_identity", issues)
        for section, values in identity_map.items():
            section_path = f"builder_identity.{section}"
            if section not in BUILDER_IDENTITY_SECTIONS:
                issues.append(
                    ConfigIssue(
                        section_path,
                        "must be labels, authors, trailers, branch_prefixes, or fix_round_mentions",
                    )
                )
                continue
            if section == "fix_round_mentions":
                for lane_name, mention in _as_mapping(values, section_path, issues).items():
                    _require_identifier(lane_name, f"{section_path}.{lane_name}", issues)
                    _require_string(mention, f"{section_path}.{lane_name}", issues)
                continue
            if section == "trailers":
                seen_trailers: dict[str, str] = {}
                for key, lane_name in _as_mapping(values, section_path, issues).items():
                    item_path = f"{section_path}.{key}"
                    token: str | None = None
                    if not isinstance(key, str):
                        issues.append(ConfigIssue(item_path, "must be a CODE_MOWER_BUILDER:<token> string"))
                    else:
                        match = _BUILDER_TRAILER_KEY_RE.match(key.strip())
                        raw_token = match.group(1) if match is not None else ""
                        normalized = re.sub(r"[\s_]+", "-", raw_token.strip().lower()) if raw_token else ""
                        if not normalized or not _BUILDER_TRAILER_TOKEN_RE.fullmatch(normalized):
                            issues.append(
                                ConfigIssue(
                                    item_path,
                                    "must match CODE_MOWER_BUILDER:<token> with alphanumeric/hyphen/underscore token",
                                )
                            )
                        else:
                            token = normalized
                    valid_lane = _require_identifier(lane_name, item_path, issues)
                    if token is not None and valid_lane is not None:
                        normalized_lane = vendor_families.normalize_vendor_token(valid_lane)
                        target_lane = _BUILDER_TRAILER_LANE_ALIASES.get(normalized_lane, normalized_lane)
                        previous = seen_trailers.get(token)
                        if previous is not None and previous != target_lane:
                            issues.append(
                                ConfigIssue(
                                    item_path,
                                    f"conflicts with normalized trailer alias {token!r} -> {previous!r}",
                                )
                            )
                        else:
                            seen_trailers[token] = target_lane
                continue
            for key, lane_name in _as_mapping(values, section_path, issues).items():
                if section == "labels":
                    _require_safe_label(str(key), f"{section_path}.{key}", issues)
                elif section == "authors":
                    _require_github_login(str(key), f"{section_path}.{key}", issues)
                else:
                    _require_string(str(key), f"{section_path}.{key}", issues)
                _require_identifier(lane_name, f"{section_path}.{key}", issues)

    _validate_tracker(config.get("tracker"), issues)
    try:
        context_contract.normalize_policy(config.get("context"))
    except context_contract.ContextError as exc:
        issues.append(ConfigIssue("context", str(exc)))

    owner_surface = config.get("owner_surface")
    if owner_surface is not None:
        owner_surface_map = _as_mapping(owner_surface, "owner_surface", issues)
        if "lane_runner_builders" in owner_surface_map:
            builders = owner_surface_map["lane_runner_builders"]
            if (not isinstance(builders, list) or not builders
                    or any(not isinstance(item, str) or item not in {"codex", "claude", "devin"} for item in builders)
                    or len(set(builders)) != len(builders)):
                issues.append(ConfigIssue("owner_surface.lane_runner_builders", "must select unique local builder lanes"))
        for key in (
            "dispatch_token_env",
            "dispatch_token_expires_var",
            "local_audit_runner_enabled_var",
            "lane_runner_enabled_var",
        ):
            if key in owner_surface_map:
                _require_env_name(owner_surface_map.get(key), f"owner_surface.{key}", issues)
        if "owner_login" in owner_surface_map:
            owner_login = owner_surface_map.get("owner_login")
            if owner_login is not None and owner_login != "":
                _require_github_login(
                    owner_login,
                    "owner_surface.owner_login",
                    issues,
                    allow_owner_placeholder=True,
                )
        for key in (
            "needs_owner_label",
            "owner_decision_label",
            "owner_sitting_label",
            "gate_override_label",
            "auto_merge_label",
            "local_audit_runner_label",
            "ready_label",
        ):
            if key in owner_surface_map:
                label_value = owner_surface_map.get(key)
                if label_value is not None and label_value != "":
                    _require_safe_label(label_value, f"owner_surface.{key}", issues)
        for key in ("phase_labels", "lane_runner_labels", "local_audit_runner_labels"):
            if key in owner_surface_map:
                _validate_safe_label_items(
                    owner_surface_map.get(key),
                    f"owner_surface.{key}",
                    issues,
                )
        raw_audit_labels = owner_surface_map.get("local_audit_runner_labels")
        raw_audit_label = owner_surface_map.get("local_audit_runner_label")
        if isinstance(raw_audit_label, str) and "," in raw_audit_label:
            issues.append(
                ConfigIssue(
                    "owner_surface.local_audit_runner_label",
                    "must not contain commas",
                )
            )
        if "local_audit_runner_labels" in owner_surface_map and raw_audit_labels is not None:
            if isinstance(raw_audit_labels, str):
                audit_label_items = [
                    part.strip() for part in raw_audit_labels.split(",") if part.strip()
                ]
            elif isinstance(raw_audit_labels, list):
                comma_items = [
                    index
                    for index, item in enumerate(raw_audit_labels)
                    if isinstance(item, str) and "," in item
                ]
                for index in comma_items:
                    issues.append(
                        ConfigIssue(
                            f"owner_surface.local_audit_runner_labels[{index}]",
                            "runner label items must not contain commas",
                        )
                    )
                audit_label_items = (
                    None
                    if comma_items
                    else [
                        str(item).strip()
                        for item in raw_audit_labels
                        if isinstance(item, str) and item.strip()
                    ]
                )
            else:
                audit_label_items = None
            if audit_label_items is not None:
                if not audit_label_items:
                    issues.append(
                        ConfigIssue(
                            "owner_surface.local_audit_runner_labels",
                            "must specify at least one runner label including 'self-hosted'",
                        )
                    )
                elif "self-hosted" not in {item.lower() for item in audit_label_items}:
                    issues.append(
                        ConfigIssue(
                            "owner_surface.local_audit_runner_labels",
                            "must include 'self-hosted' so local CLI audits never target GitHub-hosted runners",
                        )
                    )
                elif raw_audit_label not in (None, "") and isinstance(raw_audit_label, str):
                    singular = raw_audit_label.strip()
                    if singular and singular.lower() not in {
                        item.lower() for item in audit_label_items
                    }:
                        issues.append(
                            ConfigIssue(
                                "owner_surface.local_audit_runner_label",
                                "must match one of owner_surface.local_audit_runner_labels "
                                "so gate-health monitors the same runner as generated workflows",
                            )
                        )
        for key in (
            "weekly_cron",
            "gate_health_cron",
            "builder_dispatch_cron",
            "lane_runner_cron",
        ):
            if key in owner_surface_map:
                _require_cron_expression(
                    owner_surface_map.get(key),
                    f"owner_surface.{key}",
                    issues,
                )
        if "builder_wip_cap" in owner_surface_map:
            try:
                audit_limits.parse_positive_int(
                    owner_surface_map.get("builder_wip_cap"),
                    field_name="owner_surface.builder_wip_cap",
                )
            except ValueError as exc:
                issues.append(ConfigIssue("owner_surface.builder_wip_cap", str(exc)))
        if "lane_runner_max_minutes" in owner_surface_map:
            try:
                lane_runner_max_minutes = audit_limits.parse_positive_int(
                    owner_surface_map.get("lane_runner_max_minutes"),
                    field_name="owner_surface.lane_runner_max_minutes",
                )
                if lane_runner_max_minutes > LANE_MAC_RUNNER_MAX_MINUTES_LIMIT:
                    issues.append(
                        ConfigIssue(
                            "owner_surface.lane_runner_max_minutes",
                            "must be no greater than "
                            f"{LANE_MAC_RUNNER_MAX_MINUTES_LIMIT} so the generated "
                            "job timeout stays within the self-hosted GitHub Actions "
                            f"{SELF_HOSTED_ACTIONS_JOB_TIMEOUT_MAX_MINUTES}-minute maximum",
                        )
                    )
            except ValueError as exc:
                issues.append(
                    ConfigIssue("owner_surface.lane_runner_max_minutes", str(exc))
                )
        if "lane_runner_trusted_authors" in owner_surface_map:
            trusted_authors = owner_surface_map.get("lane_runner_trusted_authors")
            _validate_github_login_items(
                trusted_authors,
                "owner_surface.lane_runner_trusted_authors",
                issues,
            )

    decisions = config.get("decisions")
    if decisions is not None:
        decisions_map = _as_mapping(decisions, "decisions", issues)
        for key in decisions_map:
            if key != "authorities":
                issues.append(
                    ConfigIssue(
                        f"decisions.{key}",
                        "must be authorities",
                    )
                )
        authorities = decisions_map.get("authorities")
        if authorities is not None:
            for index, authority in enumerate(
                _as_sequence(authorities, "decisions.authorities", issues)
            ):
                _require_github_login(
                    authority,
                    f"decisions.authorities[{index}]",
                    issues,
                )

    raw_audit = config.get("audit")
    if raw_audit is not None:
        audit_map = _as_mapping(raw_audit, "audit", issues)
        for key in audit_map:
            if key not in ALLOWED_AUDIT_KEYS:
                issues.append(
                    ConfigIssue(
                        f"audit.{key}",
                        "must be one of " + ", ".join(sorted(ALLOWED_AUDIT_KEYS)),
                    )
                )
        if "blocker_severities" in audit_map:
            try:
                configured_blocker_severities({"audit": audit_map})
            except ValueError as exc:
                issues.append(ConfigIssue("audit.blocker_severities", str(exc)))
        if "docs_only_severities" in audit_map:
            try:
                configured_docs_only_severities({"audit": audit_map})
            except ValueError as exc:
                issues.append(ConfigIssue("audit.docs_only_severities", str(exc)))
        if "effort" in audit_map:
            try:
                configured_audit_effort({"audit": audit_map})
            except ValueError as exc:
                issues.append(ConfigIssue("audit.effort", str(exc)))
        for key, parser in (
            ("p2_round_limit", parse_p2_round_limit),
            ("p2_limit_require_owner", parse_p2_limit_require_owner),
            ("p2_followup_issue", parse_p2_followup_issue),
            ("protected_paths", parse_protected_paths),
        ):
            if key in audit_map:
                try:
                    parser(audit_map.get(key))
                except ValueError as exc:
                    issues.append(ConfigIssue(f"audit.{key}", str(exc)))
        if "policy_profile" in audit_map:
            raw_profile = audit_map.get("policy_profile")
            if not isinstance(raw_profile, str):
                issues.append(
                    ConfigIssue(
                        "audit.policy_profile",
                        f"must be a string naming one of {', '.join(policy_profiles.POLICY_PROFILE_NAMES)}",
                    )
                )
            else:
                try:
                    policy_profiles.resolve_policy_profile(raw_profile)
                except ValueError as exc:
                    issues.append(ConfigIssue("audit.policy_profile", str(exc)))
        if "budget_usd" in audit_map:
            try:
                audit_limits.parse_budget_usd(
                    audit_map.get("budget_usd"),
                    field_name="audit.budget_usd",
                )
            except ValueError as exc:
                issues.append(ConfigIssue("audit.budget_usd", str(exc)))
        for key in ("max_diff_bytes", "max_diff_hard_limit_bytes", "max_pr_lines"):
            if key not in audit_map:
                continue
            try:
                audit_limits.parse_positive_int(
                    audit_map.get(key),
                    field_name=f"audit.{key}",
                )
            except ValueError as exc:
                issues.append(ConfigIssue(f"audit.{key}", str(exc)))
        try:
            audit_limits.audit_limits_from_config(config)
        except ValueError as exc:
            issues.append(ConfigIssue("audit", str(exc)))

    raw_publication = config.get("publication")
    if raw_publication is not None:
        publication_map = _as_mapping(raw_publication, "publication", issues)
        for key in publication_map:
            if key not in ALLOWED_PUBLICATION_KEYS:
                issues.append(
                    ConfigIssue(
                        f"publication.{key}",
                        "must be include_structured_findings",
                    )
                )
        if "include_structured_findings" in publication_map and not isinstance(
            publication_map.get("include_structured_findings"), bool
        ):
            issues.append(
                ConfigIssue(
                    "publication.include_structured_findings",
                    "must be true or false",
                )
            )

    if (raw_gate := config.get("gate")) is not None:
        gate_map = _as_mapping(raw_gate, "gate", issues)
        issues.extend(ConfigIssue(f"gate.{key}", "must be publisher") for key in gate_map if key not in ALLOWED_GATE_KEYS)
        if "publisher" in gate_map:
            try:
                parse_gate_publisher(gate_map.get("publisher"))
            except ValueError as exc:
                issues.append(ConfigIssue("gate.publisher", str(exc)))

    if "steward" in config:
        steward_map = _as_mapping(config.get("steward"), "steward", issues)
        allowed_st = ", ".join(sorted(ALLOWED_STEWARD_KEYS))
        issues.extend(ConfigIssue(f"steward.{k}", f"must be one of {allowed_st}") for k in steward_map if k not in ALLOWED_STEWARD_KEYS)
        issues.extend(ConfigIssue(f"steward.{k}", "must be true or false") for k in ("auto_update_branch", "surface_ci_failures") if k in steward_map and type(steward_map.get(k)) is not bool)

    if (raw_bp := config.get("branch_protection")) is not None:
        bp_map, allowed_bp = _as_mapping(raw_bp, "branch_protection", issues), ", ".join(sorted(ALLOWED_BRANCH_PROTECTION_KEYS))
        issues.extend(ConfigIssue(f"branch_protection.{k}", f"must be one of {allowed_bp}") for k in bp_map if k not in ALLOWED_BRANCH_PROTECTION_KEYS)
        issues.extend(ConfigIssue(f"branch_protection.{k}", "must be true or false") for k in ("enabled", "strict", "require_pr") if k in bp_map and not isinstance(bp_map.get(k), bool))
        for k, parser in (("required_approvals", parse_branch_protection_required_approvals), ("required_checks", parse_branch_protection_required_checks), ("require_gate", parse_branch_protection_stage)):
            if k in bp_map:
                try:
                    if (parsed := parser(bp_map.get(k))) and k == "required_approvals" and bp_map.get("require_pr") is False and int(parsed) > 0: issues.append(ConfigIssue("branch_protection.required_approvals", "must be 0 when branch_protection.require_pr is false"))  # noqa: E701
                except ValueError as exc: issues.append(ConfigIssue(f"branch_protection.{k}", str(exc)))  # noqa: E701

    all_labels: dict[str, str] = {}
    for lane_id, lane in lanes.items():
        path = f"lanes.{lane_id}"
        _require_identifier(lane_id, path, issues)
        lane_map = _as_mapping(lane, path, issues)
        lane_type = lane_map.get("type")
        driver = lane_map.get("driver")
        if lane_type not in ALLOWED_LANE_TYPES:
            issues.append(ConfigIssue(f"{path}.type", f"must be one of {sorted(ALLOWED_LANE_TYPES)}"))
        if driver not in ALLOWED_DRIVERS:
            issues.append(ConfigIssue(f"{path}.driver", f"must be one of {sorted(ALLOWED_DRIVERS)}"))
        _require_string(lane_map.get("provider"), f"{path}.provider", issues)
        try:
            lane_transport(lane_id, lane_map, config=config)
        except ConfigError as exc:
            issues.append(ConfigIssue(path, str(exc)))
        if lane_map.get("trailer_lane") is not None:
            _require_identifier(lane_map.get("trailer_lane"), f"{path}.trailer_lane", issues)
        if lane_map.get("lane_config") is not None:
            _require_identifier(lane_map.get("lane_config"), f"{path}.lane_config", issues)

        labels = _as_mapping(lane_map.get("labels"), f"{path}.labels", issues)
        for label_key in ("needs", "done", "blocked"):
            label = _require_safe_label(
                labels.get(label_key),
                f"{path}.labels.{label_key}",
                issues,
            )
            if not label:
                continue
            owner = all_labels.setdefault(label, f"{lane_id}.{label_key}")
            if owner != f"{lane_id}.{label_key}":
                issues.append(ConfigIssue(f"{path}.labels.{label_key}", f"duplicates {owner}"))

        if driver == "saas_event":
            _require_identifier(lane_map.get("adapter"), f"{path}.adapter", issues)
            events = lane_map.get("events")
            if not events:
                issues.append(ConfigIssue(f"{path}.events", "saas_event lanes require events"))
            else:
                for event in _as_sequence(events, f"{path}.events", issues):
                    if event not in ALLOWED_EVENTS:
                        issues.append(ConfigIssue(f"{path}.events", f"unsupported event {event!r}"))

        if lane_map.get("informational") and lane_map.get("merge_authority"):
            issues.append(
                ConfigIssue(path, "informational lanes must not also have merge_authority")
            )

        spend_policy = lane_map.get("spend_policy")
        if spend_policy is not None and (
            not isinstance(spend_policy, str)
            or spend_policy not in ALLOWED_SPEND_POLICIES
        ):
            issues.append(
                ConfigIssue(
                    f"{path}.spend_policy",
                    f"must be one of {sorted(ALLOWED_SPEND_POLICIES)}",
                )
            )

        token_env = lane_map.get("token_env")
        if token_env is not None:
            for index, token_name in enumerate(
                _as_sequence(token_env, f"{path}.token_env", issues)
            ):
                if not isinstance(token_name, str) or not token_name:
                    issues.append(
                        ConfigIssue(
                            f"{path}.token_env[{index}]",
                            "must be a non-empty string",
                        )
                    )

        token_env_any = lane_map.get("token_env_any")
        if token_env_any is not None:
            for group_index, token_group in enumerate(
                _as_sequence(token_env_any, f"{path}.token_env_any", issues)
            ):
                group_path = f"{path}.token_env_any[{group_index}]"
                group_values = _as_sequence(token_group, group_path, issues)
                if not group_values:
                    issues.append(ConfigIssue(group_path, "must contain at least one token name"))
                    continue
                for token_index, token_name in enumerate(group_values):
                    if not isinstance(token_name, str) or not token_name:
                        issues.append(
                            ConfigIssue(
                                f"{group_path}[{token_index}]",
                                "must be a non-empty string",
                            )
                        )

        review_hygiene = lane_map.get("review_hygiene")
        if review_hygiene is not None:
            hygiene_map = _as_mapping(review_hygiene, f"{path}.review_hygiene", issues)
            if hygiene_map:
                _require_workflow_path(
                    hygiene_map.get("workflow"),
                    f"{path}.review_hygiene.workflow",
                    issues,
                )
                token = hygiene_map.get("token_env")
                if token is not None:
                    _require_string(token, f"{path}.review_hygiene.token_env", issues)

    profiles = _as_mapping(config.get("profiles", {}), "profiles", issues)
    for profile_id, profile in profiles.items():
        path = f"profiles.{profile_id}"
        if transports_valid:
            try:
                configured_transports(config, profile=profile_id)
            except ConfigError as exc:
                issues.append(ConfigIssue(path, str(exc)))
        profile_map = _as_mapping(profile, path, issues)
        _require_string(profile_map.get("description"), f"{path}.description", issues)
        for index, lane_id in enumerate(
            _as_sequence(profile_map.get("lanes"), f"{path}.lanes", issues)
        ):
            if not isinstance(lane_id, str) or not lane_id:
                issues.append(
                    ConfigIssue(f"{path}.lanes[{index}]", "must be a non-empty string")
                )
                continue
            if lane_id not in lanes:
                issues.append(ConfigIssue(f"{path}.lanes", f"unknown lane {lane_id!r}"))

    return issues


def _lane_flags(lane: Mapping[str, Any]) -> str:
    flags = []
    if lane.get("merge_authority"):
        flags.append("merge-authority")
    if lane.get("informational"):
        flags.append("informational")
    if lane.get("enabled_by_default") is False:
        flags.append("opt-in")
    trigger_policy = lane.get("trigger_policy")
    if trigger_policy and trigger_policy != "label":
        flags.append(f"trigger={trigger_policy}")
    return ", ".join(flags) if flags else "standard"


def _labels_for(lane: Mapping[str, Any]) -> Mapping[str, str]:
    labels = lane.get("labels")
    return labels if isinstance(labels, Mapping) else {}


def render_dry_run(config: Mapping[str, Any]) -> RenderedPlan:
    issues = validate_config(config)
    if issues:
        issue_text = "; ".join(f"{issue.path}: {issue.message}" for issue in issues)
        raise ConfigError(f"invalid Code Mower config: {issue_text}")

    from .provider_capabilities import normalize_config
    config = normalize_config(config)
    project = config["project"]
    repositories = config["repositories"]
    lanes: Mapping[str, Mapping[str, Any]] = config["lanes"]
    profiles: Mapping[str, Mapping[str, Any]] = config.get("profiles", {})

    labels: list[str] = []
    workflows: list[dict[str, str]] = []
    secrets: set[str] = set()
    for lane_id, lane in lanes.items():
        lane_labels = _labels_for(lane)
        labels.extend(str(lane_labels[key]) for key in ("needs", "done", "blocked"))
        secrets.update(required_secret_entries_for_lane(lane))
        workflow_kind = GENERATED_WORKFLOW_BY_DRIVER.get(str(lane["driver"]), "custom")
        workflows.append({"lane": str(lane_id), "kind": workflow_kind})

    plan = {
        "project": project["name"],
        "state_dir": project["state_dir"],
        "repositories": repositories,
        "lanes": {
            lane_id: {
                "driver": lane["driver"],
                "provider": lane["provider"],
                "labels": _labels_for(lane),
                "flags": _lane_flags(lane),
                **{key: lane[key] for key in ("product", "transport", "capabilities") if key in lane},
            }
            for lane_id, lane in lanes.items()
        },
        "labels": sorted(set(labels)),
        "required_secrets": sorted(secrets),
        "workflows": workflows,
        "profiles": {
            profile_id: {
                "description": profile.get("description", ""),
                "lanes": profile.get("lanes", []),
            }
            for profile_id, profile in profiles.items()
        },
    }

    lines = [
        "Code Mower dry-run plan",
        f"Project: {project['name']}",
        f"State dir: {project['state_dir']}",
        "",
        "Repositories:",
    ]
    for repo in repositories:
        lines.append(
            f"- {repo['slug']} (default={repo['default_branch']}, local_path_env={repo.get('local_path_env', 'n/a')})"
        )

    lines.extend(["", "Lanes:"])
    for lane_id, lane in lanes.items():
        lane_labels = _labels_for(lane)
        lines.append(
            f"- {lane_id}: {lane['type']}/{lane['driver']} provider={lane['provider']} [{_lane_flags(lane)}]"
        )
        lines.append(
            f"  labels: {lane_labels['needs']} -> {lane_labels['done']} / {lane_labels['blocked']}"
        )
        if lane.get("events"):
            lines.append(f"  events: {', '.join(lane['events'])}")
        if lane.get("adapter"):
            lines.append(f"  adapter: {lane['adapter']}")

    lines.extend(["", "Labels to ensure:"])
    lines.extend(f"- {label}" for label in plan["labels"])

    lines.extend(["", "Workflow/render targets:"])
    for workflow in workflows:
        lines.append(f"- {workflow['lane']}: {workflow['kind']}")

    lines.extend(["", "Required secrets/PAT fallbacks:"])
    if plan["required_secrets"]:
        lines.extend(f"- {secret}" for secret in plan["required_secrets"])
    else:
        lines.append("- none beyond GITHUB_TOKEN")

    if profiles:
        lines.extend(["", "Setup profiles:"])
        for profile_id, profile in profiles.items():
            lane_list = ", ".join(profile.get("lanes", []))
            lines.append(f"- {profile_id}: {lane_list}")
            lines.append(f"  {profile.get('description', '')}")

    return RenderedPlan(text="\n".join(lines) + "\n", data=plan)


def _format_issues(issues: Iterable[ConfigIssue]) -> str:
    return "\n".join(f"- {issue.path}: {issue.message}" for issue in issues)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", nargs="?", default="code-mower.example.yml")
    parser.add_argument("--json", action="store_true", help="emit dry-run plan as JSON")
    parser.add_argument("--validate-only", action="store_true", help="only validate the config")
    args = parser.parse_args(argv)

    try:
        config = load_config(Path(args.config))
        issues = validate_config(config)
        if issues:
            print(_format_issues(issues), file=sys.stderr)
            return 1
        if args.validate_only:
            print("Code Mower config OK")
            return 0
        plan = render_dry_run(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(plan.data, indent=2, sort_keys=True))
    else:
        print(plan.text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
