"""Open Merge-Bar Policy Spec v2 (`.code-mower/policy.yml`) parser, compiler, and translator."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from typing import Any

import yaml

if __package__ in {None, "", "tools"}:
    import sys
    import audit_limits, config as cm_config, effort_tier, policy_profiles, vendor_families  # type: ignore  # noqa: E401
    from yaml_subset import ConfigError  # type: ignore

    # auto_approve uses package-relative imports, even when policy_spec runs standalone.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        from code_mower import auto_approve as cm_auto_approve
    finally:
        sys.path.pop(0)
else:
    from . import audit_limits, auto_approve as cm_auto_approve, config as cm_config, effort_tier, policy_profiles, vendor_families
    from .yaml_subset import ConfigError

POLICY_SPEC_PATH, POLICY_SPEC_VERSION, REGULATED_BASELINE_PROTECTED_PATHS = ".code-mower/policy.yml", 2, ("migrations/", "auth/", "security/")
POLICY_SPEC_SCHEMA, TRANSLATE_PREVIEW_SCHEMA = "code_mower.policySpec.v2", "code_mower.policyTranslatePreview.v1"
ALLOWED_TOP_LEVEL_KEYS = frozenset({"version", "preset", "blocking", "lanes", "gate_publisher", "protected_paths", "budgets", "auto_approve", "auto_merge", "publication", "effort", "steward", "ci_required"})
ALLOWED_AUTO_MERGE_KEYS = frozenset({"enabled", "method", "require_label", "delete_branch"})
ALLOWED_PUBLICATION_KEYS = frozenset({"include_structured_findings"})
ALLOWED_STEWARD_KEYS = frozenset({"auto_update_branch", "surface_ci_failures"})
ALLOWED_AUTO_MERGE_METHODS, DEFAULT_AUTO_MERGE_METHOD, MAX_AUTO_MERGE_LABEL_LEN = frozenset({"squash"}), "squash", 50
ALLOWED_BLOCKING_KEYS, ALLOWED_BUDGET_KEYS = frozenset({"severities", "docs_only_severities", "p2_round_limit"}), frozenset({"max_diff_bytes", "max_pr_lines", "max_budget_usd"})
ALLOWED_POLICY_GATE_PUBLISHERS, DEFAULT_POLICY_GATE_PUBLISHER = frozenset({"cloud_app", "github_actions"}), "cloud_app"
DEFAULT_POLICY_LANES, DEFAULT_MAX_PR_LINES = ("codex", "claude"), 600
CODEOWNERS_CANDIDATES, CLAUDE_APPROVALS_PATH = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"), ".claude/approvals.yml"

_ALLOWED_REVIEWER_LANES, _CLAUDE_RULE_KEYS = frozenset({"codex", "claude", "antigravity"}), frozenset({"path", "paths", "protected_paths", "approvers", "owners", "reviewers"})
_CLAUDE_TOP_KEYS = _CLAUDE_RULE_KEYS | {"rules"}
_OWNER_TOKEN_RE, _EMAIL_OWNER_RE = re.compile(r"^@[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?$"), re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_APPROVER_PLAIN_RE, _SAFE_POLICY_PATH_RE, _INLINE_COMMENT_RE = re.compile(r"^@?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?$"), re.compile(r"^[A-Za-z0-9._/+-]+$"), re.compile(r"\s+#")
_AUTHOR_EXCLUSION_NOTICE = "Author-seat exclusion (merge_authority_excludes_author: true): unlike human CODEOWNERS self-review or .claude/approvals.yml, Code Mower enforces strict cross-vendor author-exclusion for every contributing commit; a builder vendor never satisfies merge authority on its own PR."
_CANONICAL_BUILDER_TOKENS: tuple[tuple[str, str], ...] = (
    ("codex", "codex"), ("claude", "claude"), ("cursor", "cursor"), ("devin", "devin"),
    ("antigravity", "antigravity"), ("gitar", "gitar"), ("grok-bot", "cursor"), ("grok-build", "cursor"), ("muse", "muse"),
)
_CANONICAL_BUILDER_AUTHORS: dict[str, str] = {
    "chatgpt-codex-connector[bot]": "codex", "claude[bot]": "claude", "cursor[bot]": "cursor",
    "devin-ai-integration": "devin", "devin-ai-integration[bot]": "devin",
    "grok-bot[bot]": "cursor", "grok-build[bot]": "cursor",
}


def _canonical_builder_identity() -> dict[str, dict[str, str]]:
    return {
        "labels": {f"builder:{tok}": lane for tok, lane in _CANONICAL_BUILDER_TOKENS},
        "authors": dict(_CANONICAL_BUILDER_AUTHORS),
        "branch_prefixes": {f"{tok}/": lane for tok, lane in _CANONICAL_BUILDER_TOKENS},
        "trailers": {f"CODE_MOWER_BUILDER:{tok}": lane for tok, lane in _CANONICAL_BUILDER_TOKENS},
    }


class PolicySpecError(ConfigError):
    """Raised when `.code-mower/policy.yml` or governance inputs fail strict validation."""


@dataclass(frozen=True)
class AutoMergePolicy:
    """Opt-in Cloud Gate auto-merge policy schema (disabled by default; no protected-path override)."""

    enabled: bool = False
    method: str = DEFAULT_AUTO_MERGE_METHOD
    require_label: str | None = None
    delete_branch: bool = True

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise PolicySpecError("auto_merge.enabled must be a boolean")
        if not isinstance(self.method, str) or self.method not in ALLOWED_AUTO_MERGE_METHODS:
            raise PolicySpecError(f"auto_merge.method must be one of {', '.join(sorted(ALLOWED_AUTO_MERGE_METHODS))}")
        if self.require_label is not None:
            if (
                not isinstance(self.require_label, str)
                or not self.require_label
                or self.require_label != self.require_label.strip()
                or len(self.require_label) > MAX_AUTO_MERGE_LABEL_LEN
                or any(not ch.isprintable() for ch in self.require_label)
            ):
                raise PolicySpecError(
                    f"auto_merge.require_label must be null or a trimmed single-line label <= {MAX_AUTO_MERGE_LABEL_LEN} chars"
                )
        if type(self.delete_branch) is not bool:
            raise PolicySpecError("auto_merge.delete_branch must be a boolean")

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "method": self.method,
            "require_label": self.require_label,
            "delete_branch": self.delete_branch,
        }


def parse_auto_merge_policy(raw: Mapping[str, Any] | None) -> AutoMergePolicy:
    """Strictly parse an opt-in `auto_merge` mapping, failing closed on any unknown key or invalid type."""
    if raw is None:
        return AutoMergePolicy()
    if not isinstance(raw, Mapping):
        raise PolicySpecError("auto_merge must be a mapping")
    _reject_unknown(raw, ALLOWED_AUTO_MERGE_KEYS, "auto_merge")
    return AutoMergePolicy(
        enabled=raw.get("enabled", False),
        method=raw.get("method", DEFAULT_AUTO_MERGE_METHOD),
        require_label=raw.get("require_label", None),
        delete_branch=raw.get("delete_branch", True),
    )


@dataclass(frozen=True)
class PublicationPolicy:
    """Audit publication schema (`solo`/`team` default to sanitized structured findings; `regulated` metadata-only)."""

    include_structured_findings: bool = False

    def __post_init__(self) -> None:
        if type(self.include_structured_findings) is not bool:
            raise PolicySpecError("publication.include_structured_findings must be a boolean")

    def to_dict(self) -> dict[str, Any]:
        return {"include_structured_findings": self.include_structured_findings}


def default_include_structured_findings_for_preset(preset: str, *, gate_publisher: str = DEFAULT_POLICY_GATE_PUBLISHER) -> bool: return gate_publisher == "cloud_app" and preset in {"solo", "team"}  # noqa: E701
def parse_publication_policy(raw: Mapping[str, Any] | None, *, default_include_structured_findings: bool = False) -> PublicationPolicy:
    """Strictly parse a `publication` mapping, failing closed on any unknown key or invalid type."""
    if raw is None:
        return PublicationPolicy(include_structured_findings=default_include_structured_findings)
    if not isinstance(raw, Mapping):
        raise PolicySpecError("publication must be a mapping")
    _reject_unknown(raw, ALLOWED_PUBLICATION_KEYS, "publication")
    return PublicationPolicy(
        include_structured_findings=raw.get("include_structured_findings", default_include_structured_findings),
    )


@dataclass(frozen=True)
class StewardPolicy:
    """Opt-in PR stewarding policy (both flags disabled by default)."""

    auto_update_branch: bool = False
    surface_ci_failures: bool = False

    def __post_init__(self) -> None:
        if type(self.auto_update_branch) is not bool: raise PolicySpecError("steward.auto_update_branch must be a boolean")  # noqa: E701
        if type(self.surface_ci_failures) is not bool: raise PolicySpecError("steward.surface_ci_failures must be a boolean")  # noqa: E701

    def to_dict(self) -> dict[str, bool]:
        return {"auto_update_branch": self.auto_update_branch, "surface_ci_failures": self.surface_ci_failures}


def parse_steward_policy(raw: Mapping[str, Any] | None) -> StewardPolicy:
    """Strictly parse an opt-in `steward` mapping, failing closed on unknown keys or invalid types."""
    if raw is None: return StewardPolicy()  # noqa: E701
    if not isinstance(raw, Mapping): raise PolicySpecError("steward must be a mapping")  # noqa: E701
    _reject_unknown(raw, ALLOWED_STEWARD_KEYS, "steward")
    return StewardPolicy(auto_update_branch=raw.get("auto_update_branch", False), surface_ci_failures=raw.get("surface_ci_failures", False))

_UNSET_PUBLICATION: Any = object()

@dataclass(frozen=True)
class PolicySpec:
    version: int; preset: str; blocking_severities: tuple[str, ...]; p2_round_limit: int | None  # noqa: E702
    lanes: tuple[str, ...]; gate_publisher: str; protected_paths: tuple[str, ...]  # noqa: E702
    max_diff_bytes: int; max_pr_lines: int; max_budget_usd: str = ""  # noqa: E702
    auto_approve: cm_auto_approve.AutoApprovePolicy = field(default_factory=cm_auto_approve.AutoApprovePolicy)
    max_pr_lines_explicit: bool = field(default=True, compare=False, repr=False)
    auto_merge: AutoMergePolicy = field(default_factory=AutoMergePolicy)
    publication: PublicationPolicy = field(default=_UNSET_PUBLICATION)
    docs_only_severities: tuple[str, ...] | None = None
    effort: str | None = None
    steward: StewardPolicy = field(default_factory=StewardPolicy)
    ci_required: bool = True

    def __post_init__(self) -> None:
        if type(self.ci_required) is not bool:
            raise PolicySpecError("ci_required must be a boolean")
        if self.publication is _UNSET_PUBLICATION:
            object.__setattr__(self, "publication", PublicationPolicy(include_structured_findings=default_include_structured_findings_for_preset(self.preset, gate_publisher=self.gate_publisher)))
        if self.docs_only_severities is not None:
            try:
                norm_docs = cm_config.parse_docs_only_severities(
                    self.docs_only_severities,
                    blocking_severities=self.blocking_severities,
                    field_name="blocking.docs_only_severities",
                )
            except ValueError as exc:
                raise PolicySpecError(str(exc)) from None
            object.__setattr__(self, "docs_only_severities", norm_docs)
        if self.effort is not None:
            try:
                norm_effort = effort_tier.parse_audit_effort(self.effort, field_name="effort")
            except ValueError as exc:
                raise PolicySpecError(str(exc)) from None
            object.__setattr__(self, "effort", norm_effort)
        if not isinstance(self.auto_approve, cm_auto_approve.AutoApprovePolicy):
            raise PolicySpecError("auto_approve must be an AutoApprovePolicy")
        if not isinstance(self.auto_merge, AutoMergePolicy):
            raise PolicySpecError("auto_merge must be an AutoMergePolicy")
        if not isinstance(self.publication, PublicationPolicy):
            raise PolicySpecError("publication must be a PublicationPolicy")
        if not isinstance(self.steward, StewardPolicy):
            raise PolicySpecError("steward must be a StewardPolicy")
        try:
            normalized = cm_auto_approve.parse_auto_approve_policy(
                self.auto_approve.to_dict(), protected_paths=self.protected_paths
            )
        except ValueError as exc:
            raise PolicySpecError(str(exc)) from None
        object.__setattr__(self, "auto_approve", normalized)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version, "preset": self.preset,
            "blocking": {
                "severities": list(self.blocking_severities),
                **({"docs_only_severities": list(self.docs_only_severities)} if self.docs_only_severities is not None else {}),
                "p2_round_limit": self.p2_round_limit,
            },
            "lanes": list(self.lanes), "gate_publisher": self.gate_publisher,
            "protected_paths": list(self.protected_paths),
            "budgets": {
                "max_diff_bytes": self.max_diff_bytes,
                **({"max_pr_lines": self.max_pr_lines} if self.max_pr_lines_explicit else {}),
                **({"max_budget_usd": self.max_budget_usd} if self.max_budget_usd else {}),
            },
            "auto_approve": self.auto_approve.to_dict(),
            "auto_merge": self.auto_merge.to_dict(),
            "publication": self.publication.to_dict(),
            **({"effort": self.effort} if self.effort is not None else {}),
            "steward": self.steward.to_dict(),
            "ci_required": self.ci_required,
        }


def _baseline_protected_paths(preset: str) -> tuple[str, ...]:
    """Return non-weakening baseline protected paths (`solo`/`team`: governance/CI boundaries; `regulated`: +auth/security/migrations)."""
    return tuple(dict.fromkeys((*cm_config.DEFAULT_PROTECTED_PATHS, *REGULATED_BASELINE_PROTECTED_PATHS))) if preset == "regulated" else cm_config.DEFAULT_PROTECTED_PATHS


def _dedupe_ci(items: Sequence[str]) -> tuple[str, ...]:
    out, seen = [], set()
    for item in items:
        if (k := item.casefold()) not in seen: seen.add(k); out.append(item)  # noqa: E701, E702
    return tuple(out)


def _reject_unknown(mapping: Mapping[str, Any], allowed: frozenset[str], scope: str) -> None:
    if unknown := sorted(str(k) for k in set(mapping) - allowed): raise PolicySpecError(f"unknown {scope} key(s): {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}")  # noqa: E701


def _validate_policy_path(value: str) -> str:
    if not _SAFE_POLICY_PATH_RE.fullmatch(value): raise PolicySpecError(f"protected_paths entry {value!r} must use safe POSIX path characters [A-Za-z0-9._/+-]")  # noqa: E701
    return value


def _read_bounded_file(path: Path, *, label: str, repo_root: Path | None = None) -> str:
    try:
        resolved = path.resolve()
        if repo_root is not None: resolved.relative_to(repo_root.resolve())  # noqa: E701
    except ValueError as exc: raise PolicySpecError(f"{label} escapes repository root") from exc  # noqa: E701
    except OSError as exc: raise PolicySpecError(f"unable to read {label}: {exc}") from None  # noqa: E701
    try:
        if path.is_symlink() or not resolved.is_file() or resolved.stat().st_size > cm_config.MAX_TRUSTED_CONFIG_BYTES:
            raise PolicySpecError(f"{label} must be a regular file <= {cm_config.MAX_TRUSTED_CONFIG_BYTES}B")
        return resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc: raise PolicySpecError(f"unable to read {label}: {exc}") from None  # noqa: E701


class _StrictBaseLoader(yaml.BaseLoader):
    def compose_node(self, parent: Any, index: Any) -> Any:
        ev = self.peek_event()
        if isinstance(ev, yaml.AliasEvent) or getattr(ev, "anchor", None) is not None: raise yaml.YAMLError("YAML anchors and aliases are not allowed")  # noqa: E701
        if getattr(ev, "tag", None) is not None: raise yaml.YAMLError(f"explicit YAML tag {ev.tag!r} is not allowed")  # noqa: E701
        return super().compose_node(parent, index)

    def construct_scalar(self, node: yaml.ScalarNode) -> Any:
        val = super().construct_scalar(node)
        return (True if val in {"true", "True"} else False if val in {"false", "False"} else None if val in {"null", "None", "~", ""} else val) if node.style is None else val

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[str, Any]:
        if not isinstance(node, yaml.MappingNode): raise yaml.constructor.ConstructorError(None, None, f"expected a mapping node, got {node.id}", node.start_mark)  # noqa: E701
        mapping: dict[str, Any] = {}
        for key_node, value_node in node.value:
            if not isinstance(key_node, yaml.ScalarNode): raise yaml.constructor.ConstructorError("while constructing a mapping", node.start_mark, "YAML mapping key must be a scalar string", key_node.start_mark)  # noqa: E701
            if (key := super().construct_scalar(key_node)) in mapping: raise yaml.constructor.ConstructorError("while constructing a mapping", node.start_mark, f"duplicate YAML key {key!r}", key_node.start_mark)  # noqa: E701
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


_StrictBaseLoader.add_constructor("tag:yaml.org,2002:str", _StrictBaseLoader.construct_scalar)


def _is_v2_version(value: Any) -> bool:
    return type(value) in {int, str} and value in {POLICY_SPEC_VERSION, str(POLICY_SPEC_VERSION)}


def _parse_strict_yaml(text: str, *, label: str = POLICY_SPEC_PATH) -> Any:
    if len(text.encode("utf-8")) > cm_config.MAX_TRUSTED_CONFIG_BYTES: raise PolicySpecError(f"{label} exceeds maximum allowed size ({cm_config.MAX_TRUSTED_CONFIG_BYTES}B)")  # noqa: E701
    try: return yaml.load(text, Loader=_StrictBaseLoader)  # noqa: E701
    except (yaml.YAMLError, RecursionError) as exc: raise PolicySpecError(f"{label}: {exc}") from None  # noqa: E701


def _parse_lanes(raw: Any, *, min_vendor_families: int) -> tuple[str, ...]:
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence) or not raw:
        raise PolicySpecError("lanes must be a non-empty list of reviewer lane IDs")
    lanes, seen, families = [], set(), set()
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not (cleaned := item.strip().lower()): raise PolicySpecError(f"lanes[{idx}] must be a non-empty lane ID string")  # noqa: E701
        if cleaned not in _ALLOWED_REVIEWER_LANES or not cm_config.SAFE_IDENTIFIER_RE.fullmatch(cleaned): raise PolicySpecError(f"lanes[{idx}] ({item!r}) is not a supported merge-authority CLI reviewer lane")  # noqa: E701
        if cleaned in seen: raise PolicySpecError(f"lanes[{idx}] duplicates reviewer lane {cleaned!r}")  # noqa: E701
        seen.add(cleaned); lanes.append(cleaned)  # noqa: E702
        if fam := vendor_families.resolve_vendor_family(cleaned): families.add(fam)  # noqa: E701
    if len(families) < min_vendor_families: raise PolicySpecError(f"lanes must include at least {min_vendor_families} independent vendor families")  # noqa: E701
    return tuple(lanes)


def _parse_budgets(raw: Any) -> tuple[int, int, str]:
    if raw is None: return audit_limits.DEFAULT_MAX_DIFF_BYTES, DEFAULT_MAX_PR_LINES, ""  # noqa: E701
    if not isinstance(raw, Mapping): raise PolicySpecError("budgets must be a mapping")  # noqa: E701
    _reject_unknown(raw, ALLOWED_BUDGET_KEYS, "budgets")
    max_diff = cm_config._parse_strict_positive_int(raw["max_diff_bytes"], field_name="budgets.max_diff_bytes", expected="a positive integer") if "max_diff_bytes" in raw else audit_limits.DEFAULT_MAX_DIFF_BYTES
    max_lines = cm_config._parse_strict_positive_int(raw["max_pr_lines"], field_name="budgets.max_pr_lines", expected="a positive integer") if "max_pr_lines" in raw else DEFAULT_MAX_PR_LINES
    if "max_budget_usd" not in raw: return max_diff, max_lines, ""  # noqa: E701
    if isinstance(val := raw["max_budget_usd"], bool) or not isinstance(val, (int, float, str, Decimal)) or not (txt := str(val).strip()):
        raise PolicySpecError("budgets.max_budget_usd must be a positive decimal USD value")
    try:
        dec = Decimal(txt)
        if not dec.is_finite() or dec <= 0 or dec != dec.quantize(Decimal("0.01")): raise PolicySpecError("budgets.max_budget_usd must be a positive USD value with at most 2 decimal places")  # noqa: E701
    except InvalidOperation as exc: raise PolicySpecError("budgets.max_budget_usd must be a positive USD value with at most 2 decimal places") from exc  # noqa: E701
    return max_diff, max_lines, audit_limits.parse_budget_usd(dec, field_name="budgets.max_budget_usd")


def parse_policy_spec(raw: Mapping[str, Any]) -> PolicySpec:
    """Validate and normalize a Policy Spec v2 mapping fail-closed."""
    if not isinstance(raw, Mapping): raise PolicySpecError("policy spec top-level document must be a mapping")  # noqa: E701
    _reject_unknown(raw, ALLOWED_TOP_LEVEL_KEYS, "policy spec")
    if not _is_v2_version(raw.get("version")):
        raise PolicySpecError(f"version must be {POLICY_SPEC_VERSION}")
    if not isinstance(raw_preset := raw.get("preset", policy_profiles.DEFAULT_POLICY_PROFILE), str):
        raise PolicySpecError("preset must be a string naming one of solo, team, regulated")
    try: profile = policy_profiles.resolve_policy_profile(raw_preset)  # noqa: E701
    except ValueError as exc: raise PolicySpecError(f"preset: {exc}") from None  # noqa: E701
    try:
        severities, docs_only_severities, p2_limit = profile.blocking_severities, None, policy_profiles.default_p2_round_limit_for_preset(profile)
        if "blocking" in raw:
            if not isinstance(raw_blk := raw["blocking"], Mapping): raise PolicySpecError("blocking must be a mapping")  # noqa: E701
            _reject_unknown(raw_blk, ALLOWED_BLOCKING_KEYS, "blocking")
            if "severities" in raw_blk:
                if isinstance(raw_sevs := raw_blk["severities"], (str, bytes, bytearray)) or not isinstance(raw_sevs, (list, tuple)): raise PolicySpecError("blocking.severities must be a list of severities")  # noqa: E701
                parsed_sevs = cm_config.parse_blocker_severities(raw_sevs, field_name="blocking.severities")
                if missing := sorted(set(profile.blocking_severities) - parsed_sevs): raise PolicySpecError(f"blocking.severities cannot weaken preset {profile.name!r} (missing {', '.join(missing)})")  # noqa: E701
                severities = tuple(s for s in cm_config.VALID_BLOCKER_SEVERITIES if s in parsed_sevs)
            if "docs_only_severities" in raw_blk:
                docs_only_severities = cm_config.parse_docs_only_severities(raw_blk["docs_only_severities"], blocking_severities=severities, field_name="blocking.docs_only_severities")
            if "p2_round_limit" in raw_blk: p2_limit = cm_config.parse_p2_round_limit(raw_blk["p2_round_limit"], field_name="blocking.p2_round_limit")  # noqa: E701
        lanes = _parse_lanes(raw["lanes"] if "lanes" in raw else DEFAULT_POLICY_LANES, min_vendor_families=profile.require_independent_peers)
        if not isinstance(gate_pub := raw.get("gate_publisher", DEFAULT_POLICY_GATE_PUBLISHER), str) or gate_pub not in ALLOWED_POLICY_GATE_PUBLISHERS:
            raise PolicySpecError(f"gate_publisher must be one of {', '.join(sorted(ALLOWED_POLICY_GATE_PUBLISHERS))}")
        extra_prot = tuple(_validate_policy_path(p) for p in cm_config.parse_protected_paths(raw["protected_paths"], field_name="protected_paths")) if "protected_paths" in raw else ()
        effective_protected_paths = _dedupe_ci((*_baseline_protected_paths(profile.name), *extra_prot))
        raw_auto_approve = raw.get("auto_approve")
        if "auto_approve" in raw and not isinstance(raw_auto_approve, Mapping):
            raise PolicySpecError("auto_approve must be a mapping")
        auto_approve = cm_auto_approve.parse_auto_approve_policy(
            raw_auto_approve, protected_paths=effective_protected_paths
        )
        raw_auto_merge = raw.get("auto_merge")
        if "auto_merge" in raw and not isinstance(raw_auto_merge, Mapping):
            raise PolicySpecError("auto_merge must be a mapping")
        auto_merge = parse_auto_merge_policy(raw_auto_merge)
        raw_publication = raw.get("publication")
        if "publication" in raw and not isinstance(raw_publication, Mapping):
            raise PolicySpecError("publication must be a mapping")
        publication = parse_publication_policy(raw_publication, default_include_structured_findings=default_include_structured_findings_for_preset(profile.name, gate_publisher=gate_pub))
        raw_steward = raw.get("steward")
        if "steward" in raw and not isinstance(raw_steward, Mapping):
            raise PolicySpecError("steward must be a mapping")
        steward = parse_steward_policy(raw_steward)
        if "budgets" in raw and raw["budgets"] is None: raise PolicySpecError("budgets must be a mapping")  # noqa: E701
        max_diff, max_lines, max_budget = _parse_budgets(raw.get("budgets"))
        max_pr_lines_explicit = isinstance(raw_budgets := raw.get("budgets"), Mapping) and "max_pr_lines" in raw_budgets
        effort = effort_tier.parse_audit_effort(raw["effort"], field_name="effort") if "effort" in raw else None
        ci_required = raw.get("ci_required", True)
        if type(ci_required) is not bool:
            raise PolicySpecError("ci_required must be a boolean")
    except PolicySpecError: raise  # noqa: E701
    except ValueError as exc: raise PolicySpecError(str(exc)) from None  # noqa: E701
    return PolicySpec(
        POLICY_SPEC_VERSION, profile.name, severities, p2_limit, lanes, gate_pub,
        effective_protected_paths, max_diff, max_lines, max_budget, auto_approve=auto_approve,
        auto_merge=auto_merge, publication=publication, max_pr_lines_explicit=max_pr_lines_explicit,
        docs_only_severities=docs_only_severities, effort=effort, steward=steward, ci_required=ci_required,
    )


def load_policy_spec_text(text: str) -> PolicySpec:
    """Parse `.code-mower/policy.yml` text strictly via PyYAML BaseLoader and validate fail-closed."""
    return parse_policy_spec(_parse_strict_yaml(text, label=POLICY_SPEC_PATH))


def load_policy_spec(path: Path) -> PolicySpec:
    """Read and validate `.code-mower/policy.yml` from disk."""
    return load_policy_spec_text(_read_bounded_file(path, label=str(path)))


def compile_policy_spec_to_config(spec_or_mapping: PolicySpec | Mapping[str, Any]) -> dict[str, Any]:
    """Expand a validated Policy Spec v2 into a canonical v1-compatible config mapping."""
    spec = spec_or_mapping if isinstance(spec_or_mapping, PolicySpec) else parse_policy_spec(spec_or_mapping)
    return {
        "version": 1, "project": {"name": "code-mower-policy", "state_dir": "~/.cache/code-mower"}, "repositories": [],
        "audit": {
            "policy_profile": spec.preset, "blocker_severities": list(spec.blocking_severities),
            **({"docs_only_severities": list(spec.docs_only_severities)} if spec.docs_only_severities is not None else {}),
            **({"effort": spec.effort} if spec.effort is not None else {}),
            "p2_round_limit": spec.p2_round_limit, "p2_limit_require_owner": spec.preset == "regulated",
            "protected_paths": list(spec.protected_paths), "max_diff_bytes": spec.max_diff_bytes,
            "max_diff_hard_limit_bytes": max(audit_limits.DEFAULT_MAX_DIFF_HARD_LIMIT_BYTES, spec.max_diff_bytes),
            "max_pr_lines": spec.max_pr_lines, **({"budget_usd": spec.max_budget_usd} if spec.max_budget_usd else {}),
        },
        "auto_approve": spec.auto_approve.to_dict(),
        "auto_merge": spec.auto_merge.to_dict(),
        "publication": spec.publication.to_dict(),
        "steward": spec.steward.to_dict(),
        "gate": {"publisher": "actions" if spec.gate_publisher == "github_actions" else "cloud_app", **({"ci_required": False} if not spec.ci_required else {})},
        "merge_authority_excludes_author": True,
        "builder_identity": _canonical_builder_identity(),
        "lanes": {
            lane: {
                "type": "audit", "driver": "local_cli", "provider": lane, "merge_authority": True,
                "labels": {"needs": f"needs-{lane}-audit", "done": f"{lane}-audit-done", "blocked": f"{lane}-audit-blocked"},
            } for lane in spec.lanes
        },
    }


def export_cloud_gate_projection(spec_or_mapping: PolicySpec | Mapping[str, Any]) -> dict[str, Any]:
    """Export a zero-content-read JSON projection consumed by Hosted Cloud Gate (`parse_repo_policy_projection`)."""
    spec = spec_or_mapping if isinstance(spec_or_mapping, PolicySpec) else parse_policy_spec(spec_or_mapping)
    compiled = compile_policy_spec_to_config(spec)
    projection: dict[str, Any] = {
        "p2_round_limit": spec.p2_round_limit,
        "p2_limit_require_owner": spec.preset == "regulated",
        "p2_followup_issue": "auto",
        "protected_paths": list(spec.protected_paths),
        "decision_authorities": [],
        "owner_logins": [],
        "gate_publisher": compiled["gate"]["publisher"],
        "auto_approve": spec.auto_approve.to_dict(),
        "auto_merge": spec.auto_merge.to_dict(),
        "pr_ops_config": {
            "lanes": compiled["lanes"],
            "builder_identity": compiled["builder_identity"],
            "merge_authority_excludes_author": compiled["merge_authority_excludes_author"],
        },
    }
    if spec.max_pr_lines_explicit:
        projection["max_pr_lines"] = spec.max_pr_lines
    if spec.blocking_severities != cm_config.VALID_BLOCKER_SEVERITIES:
        projection["blocker_severities"] = list(spec.blocking_severities)
    if spec.docs_only_severities is not None:
        projection["docs_only_severities"] = list(spec.docs_only_severities)
    if spec.effort is not None:
        projection["effort"] = spec.effort
    if spec.publication.include_structured_findings:
        projection["include_structured_findings"] = True
    if spec.steward.auto_update_branch or spec.steward.surface_ci_failures:
        projection["steward"] = spec.steward.to_dict()
    if not spec.ci_required:
        projection["ci_required"] = False
    projection["policy_profile"] = spec.preset
    return projection


_UNSET_P2_ROUND_LIMIT: Any = object()


def render_policy_yml(preset: str = policy_profiles.DEFAULT_POLICY_PROFILE, *, severities: Sequence[str] | None = None, docs_only_severities: Sequence[str] | None = None, p2_round_limit: int | None = _UNSET_P2_ROUND_LIMIT, lanes: Sequence[str] = DEFAULT_POLICY_LANES, gate_publisher: str = DEFAULT_POLICY_GATE_PUBLISHER, protected_paths: Sequence[str] = (), max_diff_bytes: int = audit_limits.DEFAULT_MAX_DIFF_BYTES, max_pr_lines: int = DEFAULT_MAX_PR_LINES, max_budget_usd: str = "", effort: str | None = None, ci_required: bool = True) -> str:
    """Render a compact, validated `.code-mower/policy.yml` (<=18 lines with default options)."""
    blocking: dict[str, Any] = {
        **({"p2_round_limit": p2_round_limit} if p2_round_limit is not _UNSET_P2_ROUND_LIMIT else {}),
        **({"severities": list(severities)} if severities is not None else {}),
        **({"docs_only_severities": list(docs_only_severities)} if docs_only_severities is not None else {}),
    }
    spec = parse_policy_spec({"version": POLICY_SPEC_VERSION, "preset": preset, "lanes": list(lanes), "gate_publisher": gate_publisher, "protected_paths": list(protected_paths), "blocking": blocking, "budgets": {"max_diff_bytes": max_diff_bytes, "max_pr_lines": max_pr_lines, **({"max_budget_usd": max_budget_usd} if max_budget_usd else {})}, **({"effort": effort} if effort is not None else {}), "ci_required": ci_required})
    base_cf = {p.casefold() for p in _baseline_protected_paths(spec.preset)}
    custom = ", ".join(f'"{p}"' for p in spec.protected_paths if p.casefold() not in base_cf)
    return "\n".join([
        f"version: {spec.version}", f"preset: {spec.preset}",
        *([f"effort: {spec.effort}"] if spec.effort is not None else []),
        "blocking:",
        f"  severities: [{', '.join(spec.blocking_severities)}]",
        *([f"  docs_only_severities: [{', '.join(spec.docs_only_severities)}]"] if spec.docs_only_severities is not None else []),
        f"  p2_round_limit: {'null' if spec.p2_round_limit is None else spec.p2_round_limit}",
        f"lanes: [{', '.join(spec.lanes)}]", f"gate_publisher: {spec.gate_publisher}",
        *(["ci_required: false"] if not spec.ci_required else []),
        f"protected_paths: [{custom}]", "budgets:",
        f"  max_diff_bytes: {spec.max_diff_bytes}", f"  max_pr_lines: {spec.max_pr_lines}",
        *([f'  max_budget_usd: "{spec.max_budget_usd}"'] if spec.max_budget_usd else []),
        "auto_merge:", "  enabled: false",
        "auto_approve:", "  enabled: false",
    ]) + "\n"


def _normalize_gov_pattern(raw_pattern: str, *, allow_unanchored: bool) -> tuple[str | None, str]:
    pattern = raw_pattern.strip()
    if pattern in {"*", "/*", "**", "/**"}: return None, "repo-wide default owner rule (maps to owners, not a specific protected path)"  # noqa: E701
    if not allow_unanchored and not pattern.startswith("/"): return None, "unanchored CODEOWNERS pattern matches at any depth; verify repo-root-anchored prefix manually"  # noqa: E701
    cand = pattern[1:] if pattern.startswith("/") else pattern
    if cand.endswith("/*"): return None, "single-level '/*' wildcard cannot be represented as a recursive protected_paths prefix without widening scope"  # noqa: E701
    cand = cand[:-2] if cand.endswith("/**") else cand
    try: return _validate_policy_path(policy_profiles._validate_path_pattern(cand)), ""  # noqa: E701
    except (ValueError, PolicySpecError): return None, "contains glob wildcard or unsupported path syntax for protected_paths"  # noqa: E701


def _extract_claude_approvals(text: str, paths: list[str], approvers: list[str], unmapped: list[dict[str, str]]) -> None:
    if not isinstance(parsed := _parse_strict_yaml(text, label=CLAUDE_APPROVALS_PATH), Mapping): raise PolicySpecError(f"{CLAUDE_APPROVALS_PATH}: top-level document must be a mapping")  # noqa: E701
    def _scan(obj: Mapping[str, Any], allowed: frozenset[str], prefix: str = "") -> None:
        unmapped.extend({"source": CLAUDE_APPROVALS_PATH, "pattern": f"{prefix}{k}", "reason": "unsupported .claude/approvals.yml key not translated"} for k in sorted(set(obj) - allowed))
        for is_path, keys in ((True, ("path", "paths", "protected_paths")), (False, ("approvers", "owners", "reviewers"))):
            for key in keys:
                if (val := obj.get(key)) is None: continue  # noqa: E701
                seq = (val,) if isinstance(val, str) else (val if isinstance(val, list) else None)
                if seq is None or any(not isinstance(it, str) or not it.strip() for it in seq): raise PolicySpecError(f"{CLAUDE_APPROVALS_PATH}: {prefix}{key} must be a non-empty string or list of strings")  # noqa: E701
                for tok in (it.strip() for it in seq):
                    if is_path:
                        norm, reason = _normalize_gov_pattern(tok, allow_unanchored=True)
                        paths.append(norm) if norm is not None else unmapped.append({"source": CLAUDE_APPROVALS_PATH, "pattern": tok, "reason": reason})
                    elif _EMAIL_OWNER_RE.fullmatch(tok) or _APPROVER_PLAIN_RE.fullmatch(tok): approvers.append(tok if ("@" in tok) else f"@{tok}")  # noqa: E701
                    else: raise PolicySpecError(f"{CLAUDE_APPROVALS_PATH}: invalid approver {tok!r} in {prefix}{key}")  # noqa: E701
    _scan(parsed, _CLAUDE_TOP_KEYS)
    if (rules := parsed.get("rules")) is not None:
        if not isinstance(rules, list) or any(not isinstance(r, Mapping) for r in rules): raise PolicySpecError(f"{CLAUDE_APPROVALS_PATH}: rules must be a list of mappings")  # noqa: E701
        for idx, rule in enumerate(rules): _scan(rule, _CLAUDE_RULE_KEYS, f"rules[{idx}].")  # noqa: E701


def translate_existing_governance(repo_root: Path | str) -> dict[str, Any]:
    """Preview translation of active `CODEOWNERS` and `.claude/approvals.yml` into `.code-mower/policy.yml`."""
    if not (root := Path(repo_root)).is_dir(): raise PolicySpecError(f"repository root does not exist or is not a directory: {root}")  # noqa: E701
    sources, inactive_co, raw_paths, raw_approvers, unmapped, active_co = [], [], [], [], [], None
    for rel in CODEOWNERS_CANDIDATES:
        if not (cand := root / rel).exists() and not cand.is_symlink(): continue  # noqa: E701
        if active_co is not None: inactive_co.append(rel); continue  # noqa: E701, E702
        active_co = rel; sources.append(rel)  # noqa: E702
        for raw_line in _read_bounded_file(cand, label=rel, repo_root=root).splitlines():
            if not (stripped := raw_line.strip()) or stripped.startswith("#") or not (tokens := _INLINE_COMMENT_RE.split(stripped, maxsplit=1)[0].strip().split()): continue  # noqa: E701
            if len(tokens) < 2: unmapped.append({"source": rel, "pattern": tokens[0], "reason": "no owners assigned (unassigns ownership in CODEOWNERS)"}); continue  # noqa: E701, E702
            norm, reason = _normalize_gov_pattern(tokens[0], allow_unanchored=False)
            raw_paths.append(norm) if norm is not None else unmapped.append({"source": rel, "pattern": tokens[0], "reason": reason})
            for tok in tokens[1:]: raw_approvers.append(tok) if (_OWNER_TOKEN_RE.fullmatch(tok) or _EMAIL_OWNER_RE.fullmatch(tok)) else unmapped.append({"source": rel, "pattern": tok, "reason": "unrecognized CODEOWNERS owner token"})  # noqa: E701
    if (approvals_path := root / CLAUDE_APPROVALS_PATH).exists() or approvals_path.is_symlink():
        sources.append(CLAUDE_APPROVALS_PATH)
        _extract_claude_approvals(_read_bounded_file(approvals_path, label=CLAUDE_APPROVALS_PATH, repo_root=root), raw_paths, raw_approvers, unmapped)
    paths, approvers = list(_dedupe_ci(raw_paths)), list(_dedupe_ci(raw_approvers))
    suggested_yml = render_policy_yml(preset=policy_profiles.DEFAULT_POLICY_PROFILE, protected_paths=paths)
    notes = [_AUTHOR_EXCLUSION_NOTICE, *([f"Ignored inactive CODEOWNERS file(s) {', '.join(inactive_co)} (GitHub uses only {active_co})."] if inactive_co else []), *(["Human CODEOWNERS/approvers are advisory in this preview (configure owner_surface.owner_login or decisions.authorities for owner overrides); automated merge-authority review runs on independent cross-vendor AI lanes."] if approvers else [])]
    return {"schema": TRANSLATE_PREVIEW_SCHEMA, "sources": sources, "discovered_protected_paths": paths, "effective_protected_paths": list(_dedupe_ci((*_baseline_protected_paths(policy_profiles.DEFAULT_POLICY_PROFILE), *paths))), "discovered_approvers": approvers, "unmapped_patterns": unmapped, "merge_authority_excludes_author": True, "semantic_differences": notes, "suggested_spec": load_policy_spec_text(suggested_yml).to_dict(), "suggested_policy_yml": suggested_yml}


def render_translate_preview_text(preview: Mapping[str, Any]) -> str:
    """Render a deterministic human-readable governance translation preview."""
    return "\n".join(["Code Mower Governance Translation Preview (.code-mower/policy.yml)", f"Sources: {', '.join(preview.get('sources') or ()) or 'none detected'}", f"Discovered protected paths: {', '.join(preview.get('discovered_protected_paths') or ()) or 'none (baseline defaults only)'}", f"Discovered approvers: {', '.join(preview.get('discovered_approvers') or ()) or 'none'}", "Author-seat exclusion: merge_authority_excludes_author=true (strict cross-vendor exclusion)", *(f"Note: {note}" for note in (preview.get("semantic_differences") or ())), *(["Unmapped patterns:", *(f"  - [{u['source']}] {u['pattern']}: {u['reason']}" for u in preview["unmapped_patterns"])] if preview.get("unmapped_patterns") else []), "", "Suggested .code-mower/policy.yml:", "---", str(preview["suggested_policy_yml"]).rstrip("\n"), "---"]) + "\n"
