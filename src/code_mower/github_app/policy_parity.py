"""Hosted Cloud Gate policy parity helpers (#1159, #1300)."""
from __future__ import annotations
import hashlib, json, math, os, re, shlex, sqlite3  # noqa: E401
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import make_dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from .. import audit_publication, config as cm_config, decisions as cm_decisions, effort_tier, p2_cap, vendor_families
from .. import audit_labeler_lib, auto_approve as cm_auto_approve, policy_profiles, policy_spec, pr_ops
from .auth import GitHubAppAuthError, InstallationPermissionError, InstallationRevokedError, MutationsHaltedError, RepositoryNotAllowedError, normalize_repo_slug
from .client import GitHubAPIError
from .profiles import PermissionProfileError
from .runtime import ReconcilerRuntime

if TYPE_CHECKING:
    from .state_store import GateStateStore
_FULL_SHA_RE, _PROTECTED_PATH_TARGETS, _FORBIDDEN_GRAD_AUTHORS, _FAIL_CLOSED_FINDINGS, _FATAL_ERRORS = re.compile(r"^[0-9a-f]{40}$"), frozenset({"protected_path", "protected-path", "protected_paths", "protected-paths"}), frozenset({"github-actions", "github-actions[bot]"}), (1, 0, 0, (), (), ()), (InstallationRevokedError, InstallationPermissionError, MutationsHaltedError, RepositoryNotAllowedError)
P2RoundEntry = NamedTuple("P2RoundEntry", [("head_sha", str), ("lane", str), ("verdict", str), ("p0", int), ("p1", int), ("p2", int), ("finding_ids", tuple[str, ...]), ("finding_files", tuple[tuple[str, str], ...]), ("finding_titles", tuple[tuple[str, str], ...]), ("timestamp", str), ("comment_id", int), ("order_index", int)])
AutoMergePolicy = policy_spec.AutoMergePolicy
RepoPolicy = make_dataclass("RepoPolicy", [("p2_round_limit", int | None, None), ("p2_limit_require_owner", bool, False), ("protected_paths", tuple[str, ...], cm_config.DEFAULT_PROTECTED_PATHS), ("decision_authorities", tuple[str, ...], ()), ("owner_logins", tuple[str, ...], ()), ("gate_publisher", str, cm_config.DEFAULT_GATE_PUBLISHER), ("gate_publisher_explicit", bool, False), ("from_default_branch_config", bool, False), ("policy_error", str | None, None),
    ("pr_ops_config", Mapping[str, Any] | None, None), ("auto_approve", cm_auto_approve.AutoApprovePolicy | None, None),
    ("max_pr_lines", int | None, None), ("max_pr_files", int | None, None),
    ("auto_merge", AutoMergePolicy, AutoMergePolicy()), ("blocker_severities", tuple[str, ...], cm_config.VALID_BLOCKER_SEVERITIES), ("docs_only_severities", tuple[str, ...] | None, None), ("policy_profile", str | None, None), ("p2_followup_issue", str | int | None, None), ("include_structured_findings", bool, False), ("effort", str | None, None), ("steward_auto_update_branch", bool, False), ("steward_surface_ci_failures", bool, False), ("ci_required", bool, True)], frozen=True)
_PR_SIZE_KEYS, _PR_SIZE_TARGETS = ("max_pr_lines", "max_pr_files"), frozenset({"pr_size", "pr-size", "pr_size_exceeded", "max_pr_lines", "max_pr_files"})
_TEST_INTEGRITY_TARGETS = frozenset({"test_integrity", "test-integrity", "test_integrity_guard_triggered"})
CONTROL_PLANE_RESOLVE_TARGETS = frozenset({"protected_path", "pr_size", "test_integrity"})
_EXACT_SHA40_RE = re.compile(r"^[0-9a-f]{40}\Z")
_AUDIT_CHECK_PREFIX, _MAX_CHECK_RUN_HINT_CHARS = "code-mower/audit/", 200
_CHECK_RUN_TITLE_RE = re.compile(r"^PR #(?P<pr>[1-9][0-9]{0,9}) (?P<lane>[a-z0-9][a-z0-9_-]{0,31}) audit - (?P<verdict>pass|blocked)$")
_CHECK_RUN_SUMMARY_HEAD_RE = re.compile(r"^(?P<title>PR #[1-9][0-9]{0,9} [a-z0-9][a-z0-9_-]{0,31} audit - (?:pass|blocked))\.(?: Findings: (?P<count>[0-9]{1,7})\.)? Digest: [0-9a-f]{64}$")
_CHECK_RUN_HEADERS: Mapping[str, tuple[int, str]] = {"| ID | Severity | File | Line | Title |": (5, "| --- | --- | --- | --- | --- |"), "| ID | Severity | File | Line | Title | Fix Hint |": (6, "| --- | --- | --- | --- | --- | --- |"), "| ID | Severity | File | Line | Title | Hint |": (6, "| --- | --- | --- | --- | --- | --- |")}
_LINE_NUM_RE = re.compile(r"^(?:0|[1-9][0-9]{0,7})$")
def _safe_api(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except _FATAL_ERRORS:
        raise
    except (GitHubAPIError, GitHubAppAuthError, ValueError):
        return None
def _validate_github_login_str(raw: Any, *, field_name: str, allow_placeholder: bool = False) -> str:
    if not isinstance(raw, str) or raw != raw.strip():
        raise ValueError(f"{field_name} entries must be trimmed GitHub login strings")
    if allow_placeholder and raw.lower() == "todo_owner_login":
        return raw.lower()
    if not cm_config.SAFE_GITHUB_LOGIN_RE.fullmatch(raw):
        raise ValueError(f"{field_name} contains an invalid GitHub login")
    return raw.lower()


def _validate_yaml_policy_identities(parsed: Mapping[str, Any]) -> None:
    owner_surface = parsed.get("owner_surface")
    if owner_surface is not None:
        if not isinstance(owner_surface, Mapping):
            raise ValueError("owner_surface must be a mapping")
        if "owner_login" in owner_surface and owner_surface["owner_login"] not in (None, ""):
            _validate_github_login_str(owner_surface["owner_login"], field_name="owner_surface.owner_login", allow_placeholder=True)
    decisions_cfg = parsed.get("decisions")
    if decisions_cfg is not None:
        if not isinstance(decisions_cfg, Mapping):
            raise ValueError("decisions must be a mapping")
        if "authorities" in decisions_cfg and decisions_cfg["authorities"] is not None:
            raw_auth = decisions_cfg["authorities"]
            if not isinstance(raw_auth, (list, tuple)):
                raise ValueError("decisions.authorities must be a list of GitHub logins")
            for item in raw_auth:
                _validate_github_login_str(item, field_name="decisions.authorities")


_PR_OPS_KEYS = {"lanes", "profiles", "builder_identity", "owner_surface", "merge_authority_excludes_author"}

def _optional_fields(data: Mapping[str, Any], protected_paths: tuple[str, ...], *, projection: bool) -> tuple[Mapping[str, Any] | None, cm_auto_approve.AutoApprovePolicy | None, AutoMergePolicy]:
    cfg = data.get("pr_ops_config", {}) if projection else {k: v for k, v in data.items() if k in _PR_OPS_KEYS and (k != "owner_surface" or v is not None)}
    if not isinstance(cfg, Mapping) or not isinstance(cfg.get("owner_surface", {}), Mapping) or (projection and data.get("auto_approve", {}) is None) or ("auto_merge" in data and data["auto_merge"] is None):
        raise ValueError("pr_ops_config, owner_surface, auto_approve and auto_merge must be mappings")
    _validate_yaml_policy_identities(cfg if projection else data)
    auto = cm_auto_approve.parse_auto_approve_policy(raw, protected_paths=protected_paths) if (raw := data.get("auto_approve")) is not None else None
    auto_merge = policy_spec.parse_auto_merge_policy(raw_am) if (raw_am := data.get("auto_merge")) is not None else AutoMergePolicy()
    try:
        if set(cfg) - _PR_OPS_KEYS or cfg.get("merge_authority_excludes_author", True) is not True:
            raise ValueError("invalid pr_ops_config")
        for key in ("lanes", "profiles"):
            if not isinstance(entries := cfg.get(key, {}), Mapping) or any(not isinstance(v, Mapping) for v in entries.values()):
                raise ValueError(f"invalid {key}")
        pr_ops.extract_lane_specs(cfg, include_non_authority=True, all_configured=True)
        if "builder_identity" in cfg:
            audit_labeler_lib.lineage_identity(cfg)
    except (ValueError, TypeError):  # Includes builder_lineage.ContractError.
        if projection:
            raise
        return None, auto, auto_merge
    return cfg or None, auto, auto_merge

def parse_repo_policy_text(text: str | None) -> RepoPolicy:
    if text is None or not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > cm_config.MAX_TRUSTED_CONFIG_BYTES:
        return RepoPolicy() if text is None else RepoPolicy(policy_error="repo_policy_invalid")
    try:
        raw = policy_spec._parse_strict_yaml(text)
        if not isinstance(raw, Mapping):
            return RepoPolicy(policy_error="repo_policy_invalid")
        if not policy_spec._is_v2_version(raw.get("version")):
            return RepoPolicy(policy_error="repo_policy_invalid")
        return parse_repo_policy_projection(raw)
    except (cm_config.ConfigError, ValueError, TypeError):
        return RepoPolicy(policy_error="repo_policy_invalid")

def _policy_from_config(parsed: Mapping[str, Any]) -> RepoPolicy:
    p2_cfg, bsevs = cm_config.p2_cap_config_from_config(parsed), cm_config.effective_blocker_severities_from_config(parsed)
    pr_ops_cfg, auto_approve, auto_merge = _optional_fields(parsed, p2_cfg.protected_paths, projection=False)
    audit = parsed.get("audit")
    limits = {
        key: cm_config._parse_strict_positive_int(audit[key], field_name=f"audit.{key}", expected="an integer >= 1")
        for key in _PR_SIZE_KEYS
        if key in cm_config.ALLOWED_AUDIT_KEYS and isinstance(audit, Mapping) and audit.get(key) is not None
    }
    pub, auth = cm_config.gate_publisher_from_config(parsed), cm_decisions.decision_authorities_from_config(parsed)
    owners = cm_decisions._configured_owner_login(surface.get("owner_login")) if isinstance(surface := parsed.get("owner_surface"), Mapping) else ()
    # .code-mower/policy.yml forbids P3 in blocking.severities (cm_config.VALID_BLOCKER_SEVERITIES).
    norm_bsevs = tuple(s for s in cm_config.VALID_BLOCKER_SEVERITIES if s in cm_config.effective_blocker_severities_from_config(parsed, include_path_escalations=False))
    docs_only_sevs = cm_config.configured_docs_only_severities(parsed, blocking_severities=norm_bsevs)
    effort = cm_config.configured_audit_effort(parsed)
    pol_prof = policy_profiles.resolve_policy_profile(audit["policy_profile"]).name if (isinstance(audit, Mapping) and audit.get("policy_profile") is not None) else None
    inc_findings = cm_config.publication_settings_from_config(parsed)["include_structured_findings"]
    steward_cfg = cm_config.steward_settings_from_config(parsed)
    ci_required = cm_config.gate_ci_required_from_config(parsed)
    return RepoPolicy(None if "P2" not in bsevs else p2_cfg.p2_round_limit, p2_cfg.p2_limit_require_owner, p2_cfg.protected_paths, tuple(dict.fromkeys(a.strip().lower() for a in auth if a.strip())), tuple(dict.fromkeys(o.strip().lower() for o in owners if o.strip())), pub, isinstance(parsed.get("gate"), Mapping) and "publisher" in parsed["gate"], True, None, pr_ops_cfg, auto_approve, auto_merge=auto_merge, blocker_severities=norm_bsevs, docs_only_severities=docs_only_sevs, effort=effort, policy_profile=pol_prof, p2_followup_issue=p2_cfg.p2_followup_issue, include_structured_findings=inc_findings, steward_auto_update_branch=steward_cfg["auto_update_branch"], steward_surface_ci_failures=steward_cfg["surface_ci_failures"], ci_required=ci_required, **limits)
def _read_strict_json_map(raw: str, fp: str) -> dict[str, Any]:
    if not raw:
        try:
            raw = Path(fp).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"failed to read config file: {exc}") from exc
    if not isinstance(pl := _strict_json_obj(raw), Mapping) or any(not str(k).strip() for k in pl) or len(norm := {str(k).strip().lower(): v for k, v in pl.items()}) != len(pl):
        raise ValueError("config must be a JSON object with unique non-empty repo keys")
    return norm
POLICY_PROJECTION_VERSION: int = 8  # Bump whenever _POLICY_PROJECTION_KEYS, projection defaults, or accepted policy versions change.
_POLICY_PROJECTION_KEYS = frozenset({
    *_PR_SIZE_KEYS,
    "p2_round_limit",
    "p2_limit_require_owner",
    "p2_followup_issue",
    "protected_paths",
    "decision_authorities",
    "owner_logins",
    "gate_publisher",
    "pr_ops_config", "auto_approve", "auto_merge", "blocker_severities", "docs_only_severities", "effort", "policy_profile", "include_structured_findings", "steward", "ci_required",
})


def _parse_projection_logins(raw: Any, *, field_name: str) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{field_name} must be a list of GitHub logins")
    return tuple(dict.fromkeys(_validate_github_login_str(item, field_name=field_name) for item in raw))


def parse_repo_policy_projection(data: Mapping[str, Any]) -> RepoPolicy:
    """Strictly parse a minimal zero-content-read JSON policy projection (fail closed)."""
    if not isinstance(data, Mapping):
        return RepoPolicy(policy_error="repo_policy_invalid")
    try:
        if policy_spec._is_v2_version(data.get("version")) and len(data) > 1:
            compiled = policy_spec.compile_policy_spec_to_config(data)
            if not (isinstance(raw_budgets := data.get("budgets"), Mapping) and "max_pr_lines" in raw_budgets):
                compiled["audit"].pop("max_pr_lines", None)
            return _policy_from_config(compiled)
        if set(data) - _POLICY_PROJECTION_KEYS:
            raise ValueError("unknown projection key")
        limits = {key: data.get(key) for key in _PR_SIZE_KEYS}
        if any(raw is not None and (type(raw) is not int or raw < 1) for raw in limits.values()):
            raise ValueError("PR size limits must be null or an integer >= 1")
        if "p2_round_limit" in data:
            raw_limit = data["p2_round_limit"]
            if raw_limit is None:
                p2_round_limit = None
            elif type(raw_limit) is int and raw_limit >= 1:
                p2_round_limit = raw_limit
            else:
                raise ValueError("p2_round_limit must be null or an integer >= 1")
        else:
            p2_round_limit = None
        if "p2_limit_require_owner" in data:
            raw_req_owner = data["p2_limit_require_owner"]
            if type(raw_req_owner) is not bool:
                raise ValueError("p2_limit_require_owner must be a boolean")
            p2_limit_require_owner = raw_req_owner
        else:
            p2_limit_require_owner = False
        p2_followup_issue = cm_config.parse_p2_followup_issue(data["p2_followup_issue"], field_name="p2_followup_issue") if "p2_followup_issue" in data else None
        protected_paths = (
            cm_config.parse_protected_paths(data["protected_paths"], field_name="protected_paths")
            if "protected_paths" in data
            else cm_config.DEFAULT_PROTECTED_PATHS
        )
        decision_authorities = (
            _parse_projection_logins(data["decision_authorities"], field_name="decision_authorities")
            if "decision_authorities" in data
            else ()
        )
        owner_logins = (
            _parse_projection_logins(data["owner_logins"], field_name="owner_logins")
            if "owner_logins" in data
            else ()
        )
        gate_publisher_explicit = "gate_publisher" in data
        pr_ops_cfg, auto_approve, auto_merge = _optional_fields(data, protected_paths, projection=True)
        gate_publisher = (
            cm_config.parse_gate_publisher(data["gate_publisher"], field_name="gate_publisher")
            if gate_publisher_explicit
            else cm_config.DEFAULT_GATE_PUBLISHER
        )
        if "blocker_severities" in data:
            if isinstance(raw_bs := data["blocker_severities"], (str, bytes, bytearray)) or not isinstance(raw_bs, (list, tuple)): raise ValueError("blocker_severities must be a list")  # noqa: E701
            blocker_severities = tuple(s for s in cm_config.VALID_BLOCKER_SEVERITIES if s in cm_config.parse_blocker_severities(raw_bs, field_name="blocker_severities"))
        else: blocker_severities = cm_config.VALID_BLOCKER_SEVERITIES  # noqa: E701
        docs_only_severities = cm_config.parse_docs_only_severities(data["docs_only_severities"], blocking_severities=blocker_severities, field_name="docs_only_severities") if "docs_only_severities" in data else None
        effort = effort_tier.parse_audit_effort(data["effort"], field_name="effort") if "effort" in data else None
        policy_profile = policy_profiles.resolve_policy_profile(data["policy_profile"]).name if data.get("policy_profile") is not None else None
        if "include_structured_findings" in data:
            if type(inc_findings := data["include_structured_findings"]) is not bool:
                raise ValueError("include_structured_findings must be a boolean")
        else:
            inc_findings = False
        if "steward" in data:
            if not isinstance(data["steward"], Mapping):
                raise ValueError("steward must be a mapping")
            steward_pol = policy_spec.parse_steward_policy(data["steward"])
        else:
            steward_pol = policy_spec.StewardPolicy()
        if "ci_required" in data:
            if type(ci_required := data["ci_required"]) is not bool:
                raise ValueError("ci_required must be a boolean")
        else:
            ci_required = True
    except (cm_config.ConfigError, ValueError, TypeError):
        return RepoPolicy(policy_error="repo_policy_invalid")
    return RepoPolicy(
        p2_round_limit,
        p2_limit_require_owner,
        protected_paths,
        decision_authorities,
        owner_logins,
        gate_publisher,
        gate_publisher_explicit,
        True,
        None,
        pr_ops_cfg,
        auto_approve,
        auto_merge=auto_merge,
        blocker_severities=blocker_severities,
        docs_only_severities=docs_only_severities,  # Projection parity; git-mode docs-only narrowing & waiver filtering run in git-checkout runners/workers.
        effort=effort,
        policy_profile=policy_profile,
        p2_followup_issue=p2_followup_issue,
        include_structured_findings=inc_findings,
        steward_auto_update_branch=steward_pol.auto_update_branch,
        steward_surface_ci_failures=steward_pol.surface_ci_failures,
        ci_required=ci_required,
        **limits,
    )


def export_repo_policy_projection(config_text: str) -> dict[str, Any]:
    """Export a minimal zero-content-read JSON policy projection from ``.code-mower/policy.yml`` text."""
    if not isinstance(config_text, str):
        raise ValueError("repo_policy_invalid")
    policy = parse_repo_policy_text(config_text)
    if policy.policy_error is not None:
        raise ValueError(policy.policy_error)
    projection: dict[str, Any] = {
        "p2_round_limit": policy.p2_round_limit,
        "p2_limit_require_owner": policy.p2_limit_require_owner,
        "protected_paths": list(policy.protected_paths),
        "decision_authorities": list(policy.decision_authorities),
        "owner_logins": list(policy.owner_logins),
    }
    if policy.gate_publisher_explicit:
        projection["gate_publisher"] = policy.gate_publisher
    for key in _PR_SIZE_KEYS:
        if (limit := getattr(policy, key)) is not None:
            projection[key] = limit
    if policy.pr_ops_config is not None:
        projection["pr_ops_config"] = policy.pr_ops_config
    if policy.auto_approve is not None:
        projection["auto_approve"] = policy.auto_approve.to_dict()
    if policy.auto_merge != AutoMergePolicy():
        projection["auto_merge"] = policy.auto_merge.to_dict()
    if policy.blocker_severities != cm_config.VALID_BLOCKER_SEVERITIES: projection["blocker_severities"] = list(policy.blocker_severities)  # noqa: E701
    if policy.docs_only_severities is not None: projection["docs_only_severities"] = list(policy.docs_only_severities)  # noqa: E701
    if policy.effort is not None: projection["effort"] = policy.effort  # noqa: E701
    if policy.policy_profile is not None: projection["policy_profile"] = policy.policy_profile  # noqa: E701
    if policy.p2_followup_issue is not None: projection["p2_followup_issue"] = policy.p2_followup_issue  # noqa: E701
    if policy.include_structured_findings: projection["include_structured_findings"] = True  # noqa: E701
    if policy.steward_auto_update_branch or policy.steward_surface_ci_failures:
        projection["steward"] = {"auto_update_branch": policy.steward_auto_update_branch, "surface_ci_failures": policy.steward_surface_ci_failures}
    if not policy.ci_required:
        projection["ci_required"] = False
    if parse_repo_policy_projection(projection).policy_error is not None:
        raise ValueError("repo_policy_invalid")
    return projection


_REMOVED_REPO_POLICY_ENV_VARS = ("CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON", "CODE_MOWER_GITHUB_APP_REPO_POLICIES_FILE")


def assert_no_removed_repo_policy_env(env: Mapping[str, str] | None = None) -> None:
    src = os.environ if env is None else env
    present = [name for name in _REMOVED_REPO_POLICY_ENV_VARS if str(src.get(name) or "").strip()]
    if present:
        raise ValueError(
            f"{', '.join(present)} removed; commit .code-mower/policy.yml and enable CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ=1"
        )


def load_p2_diff_provider_from_env(env: Mapping[str, str] | None = None) -> Callable[[str, str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None] | None:
    raw, fp = str((src := os.environ if env is None else env).get("CODE_MOWER_GITHUB_APP_P2_DIFFS_JSON") or "").strip(), str(src.get("CODE_MOWER_GITHUB_APP_P2_DIFFS_FILE") or "").strip()
    return None if (not raw and not fp) else (lambda cached: lambda repo, base_sha, head_sha: _norm_diff_pair((rec.get("changed"), rec.get("renamed", ()))) if (isinstance(data := cached if raw else _safe_api(_read_strict_json_map, "", fp), Mapping) and isinstance(ent := data.get(repo.strip().lower()), Mapping) and isinstance(rec := ent.get(f"{base_sha.lower()}...{head_sha.lower()}"), Mapping) and str(rec.get("status") or "") in {"ahead", "identical"} and rec.get("truncated") is False) else None)(_read_strict_json_map(raw, fp))
def merge_decision_authorities(*groups: Iterable[str] | None, env: Mapping[str, str] | None = None, include_env: bool = False) -> tuple[str, ...]:
    extra = (cm_decisions.decision_authorities_from_env(raw_env),) if (include_env and (raw_env := (str((src := os.environ if env is None else env).get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE") or "").strip() or str(src.get("CODE_MOWER_DECISION_AUTHORITIES") or "").strip()))) else ()
    return tuple(dict.fromkeys(c for g in (*groups, *extra) for raw in (g or ()) if (c := str(raw or "").strip().lower()) and c != "todo_owner_login"))
def _exact_sha(val: Any, target: str) -> bool:
    return isinstance(val, str) and bool(_FULL_SHA_RE.fullmatch(c := val.strip().lower())) and c == target
def _strict_json_obj(raw: str) -> Mapping[str, Any] | None:
    try:
        return pl if ((s := raw.strip()).startswith("{") and s.endswith("}") and isinstance(pl := json.loads(s, object_pairs_hook=lambda p: dict(p) if len(dict(p)) == len(p) else (_ for _ in ()).throw(ValueError("dup"))), Mapping)) else None
    except (ValueError, TypeError, RecursionError):
        return None
def latest_base_change_timestamp(timeline: Sequence[Mapping[str, Any]]) -> str:
    ev_ts = [(p2_cap._parse_timestamp(raw_ts := str(ev.get("created_at") or "").strip()), raw_ts) for ev in timeline if isinstance(ev, Mapping) and str(ev.get("event") or "").strip().lower() in {"base_ref_changed", "automatic_base_change_succeeded", "base_ref_force_pushed"}]
    return "__unknown__" if any(pts[0] != 1 for pts, _ in ev_ts) else (max(ev_ts, key=lambda x: x[0][1])[1] if ev_ts else "")
def _after_base_change(comment: Mapping[str, Any], latest_base_change_at: str) -> bool:
    return not latest_base_change_at or (latest_base_change_at != "__unknown__" and (b_ts := p2_cap._parse_timestamp(latest_base_change_at))[0] == 1 and (c_ts := p2_cap._parse_timestamp(str(comment.get("created_at") or "")))[0] == 1 and c_ts[1] > b_ts[1])
def _order_shas_to_head(items: Iterable[tuple[str, Any]], target_sha: str) -> list[str]:
    first: dict[str, Any] = {}
    [first.__setitem__(sha, key) for sha, key in items if sha not in first or key < first[sha]]
    return ordered[: ordered.index(target_sha) + 1] if target_sha in (ordered := [sha for sha, _ in sorted(first.items(), key=lambda kv: kv[1])]) else []
def required_p2_lanes(labels: Iterable[str], *, blocked_head_lanes: Iterable[str], norm_builder: Callable[[str], str], norm_product: Callable[[str], str], recognized_builders: frozenset[str]) -> tuple[frozenset[str], set[str]] | None:
    label_set = set(labels)
    if not (b_norms := [norm_builder(lbl.split(":", 1)[1].strip()) for lbl in label_set if lbl.lower().startswith("builder:")]) or any(n not in recognized_builders for n in b_norms):
        return None
    b_lanes, needed, blk_head, blk_lbls = set(b_norms) - {"human", "external-bot"}, {norm_product(lbl[6:].removesuffix("-audit").removesuffix("-review")) for lbl in label_set if lbl.startswith("needs-") and lbl.endswith(("-audit", "-review"))} - {""}, {ln for ln in blocked_head_lanes if ln}, {norm_product(lbl.removesuffix("-audit-blocked").removesuffix("-review-blocked")) for lbl in label_set if lbl.endswith(("-audit-blocked", "-review-blocked"))} - {""}
    req = frozenset(ln for ln in (needed | blk_lbls | blk_head) if ln not in b_lanes and not any(vendor_families.same_vendor_family(ln, b) for b in b_lanes))
    return (req, b_lanes) if (req and blk_lbls.issubset(req) and blk_head.issubset(req)) else None
def effective_decision_authorities(snapshot: Any, *, owners: Iterable[str]) -> tuple[str, ...]:
    return merge_decision_authorities(snapshot.decision_authorities) if getattr(snapshot, "decision_authorities_override", False) else (merge_decision_authorities(cm_decisions.decision_authorities_from_env(ov)) if (ov := os.environ.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE", "").strip()) else merge_decision_authorities(snapshot.repo_policy.decision_authorities if snapshot.repo_policy is not None else (), snapshot.decision_authorities, owners))

def has_exact_head_pr_size_waiver(
    comments: Sequence[Mapping[str, Any]], *, authorities: Iterable[str], head_sha: str,
    owner_authorities: Iterable[str] = (), pr_author: str = "", base_ref: str = "", base_sha: str = "",
    latest_base_change_at: str = "", allow_solo_owner_self: bool = False, repo_owner: str = "",
    allow_solo_org: bool = False,
) -> bool:
    _, waived = collect_trusted_decisions(
        comments, authorities=authorities, head_sha=head_sha, owner_authorities=owner_authorities,
        pr_author=pr_author, base_ref=base_ref, base_sha=base_sha, latest_base_change_at=latest_base_change_at,
        allow_solo_owner_self=allow_solo_owner_self, repo_owner=repo_owner, allow_solo_org=allow_solo_org,
        waiver_targets=_PR_SIZE_TARGETS)
    return waived


def has_exact_head_test_integrity_waiver(
    comments: Sequence[Mapping[str, Any]], *, authorities: Iterable[str], head_sha: str,
    owner_authorities: Iterable[str] = (), pr_author: str = "", base_ref: str = "", base_sha: str = "",
    latest_base_change_at: str = "", allow_solo_owner_self: bool = False, repo_owner: str = "",
    allow_solo_org: bool = False,
) -> bool:
    _, waived = collect_trusted_decisions(
        comments, authorities=authorities, head_sha=head_sha, owner_authorities=owner_authorities,
        pr_author=pr_author, base_ref=base_ref, base_sha=base_sha, latest_base_change_at=latest_base_change_at,
        allow_solo_owner_self=allow_solo_owner_self, repo_owner=repo_owner, allow_solo_org=allow_solo_org,
        waiver_targets=_TEST_INTEGRITY_TARGETS)
    return waived

def collect_trusted_decisions(comments: Sequence[Mapping[str, Any]], *, authorities: Iterable[str], head_sha: str, owner_authorities: Iterable[str] = (), pr_author: str = "", base_ref: str = "", base_sha: str = "", latest_base_change_at: str = "", allow_solo_owner_self: bool = False, repo_owner: str = "", allow_solo_org: bool = False, waiver_targets: frozenset[str] = _PROTECTED_PATH_TARGETS) -> tuple[tuple[cm_decisions.DecisionRecord, ...], bool]:
    owners, target, pr_auth = merge_decision_authorities(owner_authorities), str(head_sha or "").strip().lower(), str(pr_author or "").strip().lower()
    if not (allowed := merge_decision_authorities(authorities)) or not _FULL_SHA_RE.fullmatch(target):
        return (), False
    ro = str(repo_owner or "").strip().lower()
    solo_self = allow_solo_owner_self is True and len(owners) == 1 and bool(ro) and (allow_solo_org is True or owners[0] == ro)
    active = comments if not latest_base_change_at else [c for c in comments if isinstance(c, Mapping) and _after_base_change(c, latest_base_change_at)]
    records, seen, prot, mx = [], set(), False, cm_decisions.MAX_DECISION_FIELD_CHARS
    for c in active:
        if isinstance(c, Mapping) and cm_decisions.decision_comment_is_trusted(c, authorities=allowed):
            author, source = str(((c.get("user") or {}).get("login")) or "").strip(), str(c.get("html_url") or c.get("url") or (f"comment:{c.get('id')}" if c.get("id") else ""))
            owner_allowed = author.lower() in owners and (solo_self or (bool(pr_auth) and author.lower() != pr_auth))
            for m in cm_decisions.DECISION_MARKER_RE.finditer(str(c.get("body") or "")):
                if (pl := _strict_json_obj(m.group(1))) is not None:
                    if (did := str(pl.get("id") or "").strip()) and (by := str(pl.get("by") or "").strip().lower()) in cm_decisions.VALID_DECISION_ACTORS and ((raw_sha := pl.get("head_sha")) is None or _exact_sha(raw_sha, target)) and ("base_ref" not in pl or str(pl.get("base_ref") or "").strip() == base_ref) and ("base_sha" not in pl or _exact_sha(pl.get("base_sha"), base_sha.lower())):
                        scope, resolves, fid, ref = str(pl.get("scope") or "").strip().lower(), str(pl.get("resolves") or "").strip(), str(pl.get("finding_id") or "").strip(), str(pl.get("ref") or "").strip()
                        prot = prot or (owner_allowed and by == "owner" and (scope in waiver_targets or (scope == "topic" and resolves.lower() in waiver_targets)) and (_exact_sha(raw_sha, target) or _exact_sha(ref, target)))
                        if scope == "finding" and fid and (key := (did[:mx], "finding", resolves[:mx], by, fid[:mx], ref[:mx])) not in seen:
                            seen.add(key), records.append(cm_decisions.DecisionRecord(*key, source, author))
                else:
                    try:
                        kvs = [(k.strip().lower(), v) for p in shlex.split(m.group(1), comments=False, posix=True) if "=" in p for k, v in (p.split("=", 1),) if k.strip()]
                    except ValueError:
                        continue
                    if len(f := dict(kvs)) == len(kvs) and ("head_sha" not in f or _exact_sha(f["head_sha"], target)) and ("base_ref" not in f or f["base_ref"].strip() == base_ref) and ("base_sha" not in f or _exact_sha(f["base_sha"], base_sha.lower())) and (rec := cm_decisions._record_from_fields(f)) is not None:
                        prot = prot or (owner_allowed and rec.by == "owner" and rec.scope == "topic" and rec.resolves.strip().lower() in waiver_targets and (_exact_sha(f.get("head_sha"), target) or _exact_sha(rec.ref, target)))
                        if (key := (rec.id, rec.scope, rec.resolves, rec.by, rec.finding_id, rec.ref)) not in seen:
                            seen.add(key), records.append(cm_decisions.DecisionRecord(*key, source, author))
    return tuple(records), prot


def _cp_entry_after_base_change(entry: Mapping[str, Any], latest_base_change_at: str) -> bool:
    if not latest_base_change_at:
        return True
    if latest_base_change_at == "__unknown__" or (b_ts := p2_cap._parse_timestamp(latest_base_change_at))[0] != 1:
        return False
    created = entry.get("created_at")
    if not isinstance(created, bool) and isinstance(created, (int, float)) and math.isfinite(float(created)):
        return math.floor(float(created)) > math.floor(b_ts[1])
    if isinstance(created, str):
        c_ts = p2_cap._parse_timestamp(created)
        return c_ts[0] == 1 and math.floor(c_ts[1]) > math.floor(b_ts[1])
    return False


def collect_control_plane_decisions_from_entries(
    entries: Sequence[Mapping[str, Any]], *, repo: str, pr_number: int, head_sha: str,
    owner_changes_requested: bool = False, latest_base_change_at: str = "",
    authorities: Iterable[str] = (), owner_authorities: Iterable[str] = (), pr_author: str = "",
    allow_solo_owner_self: bool = False, allow_solo_org: bool = False,
    decision_authorities_override: bool = False,
) -> tuple[tuple[cm_decisions.DecisionRecord, ...], frozenset[str]]:
    """Extract exact-HEAD DecisionRecords and resolved guardrails from control-plane decisions."""
    target = str(head_sha or "").strip().lower()
    if owner_changes_requested or not entries or _EXACT_SHA40_RE.fullmatch(target) is None:
        return (), frozenset()
    try:
        norm_repo = normalize_repo_slug(repo)
    except RepositoryNotAllowedError:
        return (), frozenset()
    owners, allowed = merge_decision_authorities(owner_authorities), merge_decision_authorities(authorities)
    if decision_authorities_override and not allowed:
        return (), frozenset()
    repo_owner, pr_auth = norm_repo.split("/", 1)[0], str(pr_author or "").strip().lower()
    records: list[cm_decisions.DecisionRecord] = []
    seen_waives: set[str] = set()
    resolved: set[str] = set()
    mx = cm_decisions.MAX_DECISION_FIELD_CHARS
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        raw_sha = entry.get("head_sha")
        if not isinstance(raw_sha, str) or raw_sha != target:
            continue
        if "repo" in entry and (not isinstance(raw_r := entry.get("repo"), str) or _safe_api(normalize_repo_slug, raw_r) != norm_repo):
            continue
        if "pr_number" in entry and (type(entry.get("pr_number")) is not int or entry["pr_number"] != pr_number):
            continue
        if not _cp_entry_after_base_change(entry, latest_base_change_at):
            continue
        actor = str(entry.get("actor") or "").strip()[:120]
        actor_l = actor.lower()
        if not actor_l:
            continue
        solo_self = (
            allow_solo_owner_self is True
            and bool(repo_owner)
            and ((len(owners) == 1 and (allow_solo_org is True or owners[0] == repo_owner)) or (not owners and not allow_solo_org and actor_l == repo_owner))
        )
        if pr_auth and actor_l == pr_auth and not solo_self:
            continue
        if (not owners or actor_l in owners) and (not decision_authorities_override or actor_l in allowed) and isinstance(raw_res := entry.get("resolves") or (), Sequence) and not isinstance(raw_res, (str, bytes)):
            resolved.update(tok for tok in raw_res if isinstance(tok, str) and tok in CONTROL_PLANE_RESOLVE_TARGETS)
        if (not allowed or actor_l in allowed) and isinstance(raw_waives := entry.get("waives") or (), Sequence) and not isinstance(raw_waives, (str, bytes)):
            dkey = str(entry.get("decision_key") or "").strip()[:12] or "WAIVE"
            for fid in raw_waives:
                if isinstance(fid, str) and "\n" not in fid and "\r" not in fid and cm_decisions.AUDIT_PUBLICATION_STABLE_ID_RE.fullmatch(fid) is not None and fid not in seen_waives:
                    seen_waives.add(fid)
                    records.append(cm_decisions.DecisionRecord(f"CP-{dkey}-{fid}"[:mx], "finding", "", "owner", fid, target, "control_plane", actor, target))
    return tuple(records), frozenset(resolved)


def collect_control_plane_decisions(
    snapshot: Any, *, allow_solo_owner_self: bool = False, allow_solo_org: bool = False,
) -> tuple[tuple[cm_decisions.DecisionRecord, ...], frozenset[str]]:
    pol = getattr(snapshot, "repo_policy", None)
    owners = merge_decision_authorities(pol.owner_logins if pol is not None else (), getattr(snapshot, "owner_logins", ()))
    override = bool(getattr(snapshot, "decision_authorities_override", False) or os.environ.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE", "").strip())
    return collect_control_plane_decisions_from_entries(
        getattr(snapshot, "control_plane_decisions", ()) or (),
        repo=snapshot.repo, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha,
        owner_changes_requested=bool(getattr(snapshot, "owner_changes_requested", False)),
        latest_base_change_at=str(getattr(snapshot, "latest_base_change_at", "") or ""),
        authorities=effective_decision_authorities(snapshot, owners=owners),
        owner_authorities=owners, pr_author=str(getattr(snapshot, "author", "") or ""),
        allow_solo_owner_self=allow_solo_owner_self, allow_solo_org=allow_solo_org,
        decision_authorities_override=override,
    )


def has_control_plane_resolve(
    snapshot: Any, target: str, *, allow_solo_owner_self: bool = False, allow_solo_org: bool = False,
) -> bool:
    return target in CONTROL_PLANE_RESOLVE_TARGETS and target in collect_control_plane_decisions(snapshot, allow_solo_owner_self=allow_solo_owner_self, allow_solo_org=allow_solo_org)[1]
def _min_p2_eval_rounds(repo_policy: RepoPolicy, required_lanes: frozenset[str]) -> int:
    assert repo_policy.p2_round_limit is not None
    if not repo_policy.p2_limit_require_owner and len(required_lanes) >= 2:
        return min(repo_policy.p2_round_limit, p2_cap.single_lane_p2_convergence_rounds(repo_policy.policy_profile))
    return repo_policy.p2_round_limit
def evaluate_p2_history(entries: Sequence[P2RoundEntry], *, current_head_sha: str, repo_policy: RepoPolicy, required_lanes: frozenset[str], current_ci_passed: bool, round_diffs: Mapping[tuple[str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]]], round_ci_passed: Mapping[str, bool], allow_below_limit: bool = False) -> p2_cap.P2CapEvaluation | None:
    if repo_policy.p2_round_limit is None or not required_lanes or not current_ci_passed or not _FULL_SHA_RE.fullmatch(target := str(current_head_sha or "").strip().lower()):
        return None
    min_rounds = 1 if allow_below_limit else _min_p2_eval_rounds(repo_policy, required_lanes)
    if len(ordered := _order_shas_to_head(((e.head_sha, (pts, e.comment_id, e.order_index)) for e in entries if e.lane in required_lanes and (pts := p2_cap._parse_timestamp(e.timestamp))[0] == 1), target)) < min_rounds:
        return None
    diffs, reset_idx = {ordered[0]: ((), ())}, 0
    for idx in range(1, len(ordered)):
        reset_idx, diffs[ordered[idx]] = (idx, ((), ())) if (pair := round_diffs.get((ordered[idx - 1], ordered[idx]))) is None else (reset_idx, pair)
    return None if (len(verified := set(ordered[reset_idx:])) < min_rounds or target not in verified) else _safe_api(p2_cap.evaluate_p2_cap, [p2_cap.AuditRoundRecord(e.head_sha, e.lane, e.p0, e.p1, e.p2, current_ci_passed if e.head_sha == target else bool(round_ci_passed.get(e.head_sha, False)), e.finding_ids, e.timestamp, e.finding_files, *diffs.get(e.head_sha, ((), ())), e.finding_titles) for e in entries if e.head_sha in verified and e.lane in required_lanes], current_head_sha=target, p2_round_limit=repo_policy.p2_round_limit, require_owner=repo_policy.p2_limit_require_owner, required_lanes=required_lanes, current_ci_passed=current_ci_passed, single_lane_convergence_rounds=p2_cap.single_lane_p2_convergence_rounds(repo_policy.policy_profile))
def find_winning_p2_graduation_marker(evaluation: p2_cap.P2CapEvaluation, *, comments: Sequence[Mapping[str, Any]], pr_number: int, head_sha: str, trusted_authors: Iterable[str], base_ref: str = "", base_sha: str = "", latest_base_change_at: str = "") -> tuple[int | None, int | str] | None:
    trusted, target, need = {a for raw in trusted_authors if (a := str(raw).strip().lower()) and a not in _FORBIDDEN_GRAD_AUTHORS}, head_sha.lower(), set(evaluation.remaining_finding_ids)
    for c in reversed(comments):
        if isinstance(c, Mapping) and str(((c.get("user") or {}).get("login")) or "").strip().lower() in trusted and _after_base_change(c, latest_base_change_at) and p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX in (body := str(c.get("body") or "")) and (pl := _strict_json_obj(body.split(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX, 1)[1].split(" -->", 1)[0])) and str(pl.get("head_sha") or "").lower() == target and ("base_ref" not in pl or str(pl.get("base_ref") or "").strip() == base_ref) and ("base_sha" not in pl or _exact_sha(pl.get("base_sha"), base_sha.lower())) and type(pl.get("counted_rounds")) is int and pl["counted_rounds"] == evaluation.counted_rounds and type(pl.get("limit")) is int and pl["limit"] == evaluation.limit and ("pr_number" not in pl or (type(pl["pr_number"]) is int and pl["pr_number"] == pr_number)) and isinstance(fids := pl.get("remaining_finding_ids"), list) and need.issubset(str(x) for x in fids) and ((type(ref := pl.get("followup_issue")) is int and ref > 0) or (isinstance(ref, str) and p2_cap._SAFE_ISSUE_REF_RE.fullmatch(ref.strip()))):
            return (c.get("id") if type(c.get("id")) is int and c["id"] >= 1 else None), (ref if type(ref) is int else ref.strip())
    return None
def resolve_p2_cap_verdict(evaluation: p2_cap.P2CapEvaluation | None, *, comments: Sequence[Mapping[str, Any]], pr_number: int, head_sha: str, protected_hits: Sequence[str], independent_passed: Sequence[str], trusted_authors: Iterable[str], base_ref: str = "", base_sha: str = "", latest_base_change_at: str = "") -> tuple[str, str, tuple[str, ...]] | None:
    """Resolve P2-cap gate verdict; non-protected paths auto-graduate once logged, while protected security/governance paths require owner check-in."""
    if evaluation is None or not (evaluation.eligible or evaluation.owner_decision_required) or not independent_passed:
        return None
    if protected_hits or evaluation.owner_decision_required:
        return ("pending", f"P2 cap {evaluation.counted_rounds}/{evaluation.limit} reached on protected path ({protected_hits[0]}); owner check-in required."[:140], ("p2_round_limit_protected_path_owner_checkin",)) if protected_hits else ("pending", f"P2 cap {evaluation.counted_rounds}/{evaluation.limit} reached on {head_sha[:7]}; owner decision required."[:140], ("p2_cap_owner_decision_required",))
    if (hit := find_winning_p2_graduation_marker(evaluation, comments=comments, pr_number=pr_number, head_sha=head_sha, trusted_authors=trusted_authors, base_ref=base_ref, base_sha=base_sha, latest_base_change_at=latest_base_change_at)) is not None:
        return ("success", f"P0/P1 clean; P2 cap {evaluation.counted_rounds}/{evaluation.limit} graduated (logged to {f'#{hit[1]}' if type(hit[1]) is int else hit[1]})."[:140], ("p2_round_limit_graduated",))
    return ("pending", f"P2 cap {evaluation.counted_rounds}/{evaluation.limit} eligible on {head_sha[:7]}; waiting for follow-up issue log."[:140], ("p2_cap_followup_logging_required",))
def _prs_match(prs: Any, pr_number: int, base_branch: str, *, require_present: bool = False) -> bool:
    return (not require_present and not (isinstance(prs, list) and prs)) or (isinstance(prs, list) and any(isinstance(e, Mapping) and e.get("number") == pr_number and (not base_branch or (isinstance(b := e.get("base"), Mapping) and str(b.get("ref") or "").strip() == base_branch)) for e in prs))
def _norm_diff_pair(raw: Any) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None:
    return (tuple(sorted({s for x in raw[0] if isinstance(x, str) and (s := x.strip())})), tuple(sorted({(a.strip(), b.strip()) for p in raw[1] if isinstance(p, (tuple, list)) and len(p) == 2 and isinstance(a := p[0], str) and isinstance(b := p[1], str) and a.strip() and b.strip()}))) if (isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[0], (tuple, list)) and isinstance(raw[1], (tuple, list)) and len(raw[0]) < 300 and len(raw[1]) < 300 and all(isinstance(x, str) and x.strip() for x in raw[0]) and all(isinstance(p, (tuple, list)) and len(p) == 2 and isinstance(p[0], str) and isinstance(p[1], str) and p[0].strip() and p[1].strip() for p in raw[1])) else None
def _wf_not_before_pr(wf_created_at: Any, pr_created_at: str) -> bool:
    return (p_ts := p2_cap._parse_timestamp(str(pr_created_at or "")))[0] == 1 and (w_ts := p2_cap._parse_timestamp(str(wf_created_at or "")))[0] == 1 and w_ts[1] >= p_ts[1]
def classify_housekeeping_workflow(wf: Mapping[str, Any] | None, *, slug: str, repo_id: int, pr_number: int, target_sha: str, default_branch: str, base_branch: str, run_suite_id: int | None, touched_paths: frozenset[str] | None, hk_wf_re: re.Pattern[str], pr_hk_wf_re: re.Pattern[str], head_ref: str = "", commit_pulls: Sequence[Mapping[str, Any]] | None = None, latest_base_change_at: str = "__unknown__", pr_created_at: str = "") -> tuple[str | None, bool, bool]:
    if not isinstance(wf, Mapping) or not isinstance(wfr := wf.get("repository"), Mapping) or str(wfr.get("full_name") or "").lower() != slug or wfr.get("id") != repo_id or not (wfp := str(wf.get("path") or "").strip()):
        return None, False, False
    wfs, wf_sha, prs, ev = (wf.get("check_suite_id") if type(wf.get("check_suite_id")) is int and wf.get("check_suite_id") > 0 else None), str(wf.get("head_sha") or "").strip().lower(), wf.get("pull_requests"), str(wf.get("event") or "").strip().lower()
    suite_match = wfs is None or run_suite_id is None or run_suite_id == wfs
    if hk_wf_re.fullmatch(wfp.lower()) is None:
        return None, False, (suite_match and (not wf_sha or wf_sha == target_sha) and _prs_match(prs, pr_number, base_branch, require_present=True))
    ev_ok = ev == "pull_request_target" or (ev == "pull_request" and pr_hk_wf_re.fullmatch(wfp.lower()) is not None and isinstance(wf.get("head_repository"), Mapping) and wf["head_repository"].get("id") == repo_id and touched_paths is not None and wfp.lower() not in touched_paths)
    empty_prt_ok = ev == "pull_request_target" and isinstance(prs, list) and not prs and bool(head_ref) and str(wf.get("head_branch") or "").strip() == head_ref and isinstance(wf.get("head_repository"), Mapping) and wf["head_repository"].get("id") == repo_id and isinstance(commit_pulls, list) and len(commit_pulls) == 1 and _wf_not_before_pr(wf.get("created_at"), pr_created_at) and _after_base_change({"created_at": str(wf.get("created_at") or "")}, latest_base_change_at)
    eff_prs = commit_pulls if empty_prt_ok else prs
    src_ok = isinstance(eff_prs, list) and bool(eff_prs) and all(isinstance(e, Mapping) and isinstance(b := e.get("base"), Mapping) and isinstance(br := b.get("repo"), Mapping) and str(b.get("ref") or "").strip() == default_branch and br.get("id") == repo_id for e in eff_prs) and any(e.get("number") == pr_number and (empty_prt_ok or (isinstance(e.get("head"), Mapping) and str(e["head"].get("sha") or "").strip().lower() == target_sha)) for e in eff_prs)
    return (wfp if (wfs is not None and run_suite_id == wfs and wf_sha == target_sha and default_branch and base_branch == default_branch and ev_ok and src_ok) else None), suite_match, False
def _check_historical_ci_passed(client: Any, slug: str, sha: str, *, pr_number: int, base_branch: str, is_internal_check: Callable[..., bool], housekeeping_re: re.Pattern[str], passing_conclusions: frozenset[str], verify_hk: Callable[[Mapping[str, Any], str, frozenset[str] | None], tuple[str | None, bool, bool]] | None, touched_paths: frozenset[str] | None, check_runs: Sequence[Mapping[str, Any]] | None = None, ci_required: bool = True) -> bool:
    target_sha = str(sha or "").strip().lower()
    runs = check_runs if check_runs is not None else _safe_api(client.list_check_runs, slug, sha)
    if not target_sha or runs is None or (statuses := _safe_api(client.list_commit_statuses, slug, sha)) is None:
        return False
    passing, seen_ctx = False, set()
    for run in runs:
        if not isinstance(run, Mapping):
            return False
        name, app_slug = str(run.get("name") or "").strip(), (str(run["app"].get("slug") or "") if isinstance(run.get("app"), Mapping) else None)
        if not ((rsha := str(run.get("head_sha") or "").strip().lower()) and rsha != target_sha):
            is_ga = str(app_slug or "").strip().lower() == "github-actions"
            is_ga_hk = is_ga and housekeeping_re.fullmatch(name.lower()) is not None
            wf_path, is_hk_pass, is_non_hk = verify_hk(run, target_sha, touched_paths) if (verify_hk and (is_ga_hk or (is_ga and run.get("details_url")))) else (None, False, False)
            if not is_internal_check(name, app_slug=app_slug, is_check_run=True, verified_workflow_path=wf_path):
                if str(run.get("status") or "").lower() != "completed" or (conc := str(run.get("conclusion") or "").lower()) not in passing_conclusions:
                    return False
                passing = passing or (conc == "success" and (is_non_hk if (is_ga and verify_hk) else _prs_match(run.get("pull_requests"), pr_number, base_branch, require_present=True)) and _prs_match(run.get("pull_requests"), pr_number, base_branch) and not (is_hk_pass or (is_ga_hk and not is_non_hk)))
    for st in statuses:
        if not isinstance(st, Mapping):
            return False
        ctx = str(st.get("context") or "").strip()
        if is_internal_check(ctx, is_check_run=False) or ctx in seen_ctx:
            continue
        seen_ctx.add(ctx)
        if str(st.get("state") or "").lower() != "success":
            return False
    return passing or not ci_required
def _check_run_after_base_change(run: Mapping[str, Any], latest_base_change_at: str) -> bool:
    if not latest_base_change_at: return True  # noqa: E701
    ts_vals = [ts for k in ("started_at", "completed_at") if (ts := str(run.get(k) or "").strip())]
    return bool(ts_vals) and all(_after_base_change({"created_at": ts}, latest_base_change_at) for ts in ts_vals)
def _check_run_timestamp(run: Mapping[str, Any]) -> str:
    return str(run.get("completed_at") or run.get("started_at") or "").strip()
def _valid_check_run_ts(run: Mapping[str, Any]) -> str:
    ts = _check_run_timestamp(run)
    return ts if p2_cap._parse_timestamp(ts)[0] == 1 else ""
def _is_newer_check_run(cand_key: tuple[str, int, int], prev_key: tuple[str, int, int] | None) -> bool:
    if prev_key is None: return True  # noqa: E701
    if cand_key[0] and prev_key[0]: return cand_key >= prev_key  # noqa: E701
    return (cand_key[1], cand_key[2]) >= (prev_key[1], prev_key[2]) if (cand_key[1] > 0 and prev_key[1] > 0) else cand_key >= prev_key
def _check_run_header_matches(run: Mapping[str, Any], *, expected_lane: str, expected_pr_number: int, expected_verdict: str, norm_lane: Callable[[str], str]) -> tuple[bool, int | None]:
    if str(run.get("status") or "").lower() != "completed" or str(run.get("conclusion") or "").lower() != ("success" if expected_verdict == "pass" else "failure") or not isinstance(output := run.get("output"), Mapping): return False, None  # noqa: E701
    title = str(output.get("title") or "")
    if (m := _CHECK_RUN_TITLE_RE.fullmatch(title)) is None or int(m.group("pr")) != expected_pr_number or norm_lane(m.group("lane")) != expected_lane or m.group("verdict") != expected_verdict: return False, None  # noqa: E701
    if not isinstance(raw_summary := output.get("summary"), str) or not raw_summary or (sm := _CHECK_RUN_SUMMARY_HEAD_RE.fullmatch(raw_summary.split("\n", 1)[0])) is None or sm.group("title") != title: return False, None  # noqa: E701
    return True, (int(sm.group("count")) if sm.group("count") is not None else None)
def parse_check_run_findings(run: Mapping[str, Any], *, expected_lane: str, expected_pr_number: int, norm_lane: Callable[[str], str], blocker_severities: Sequence[str] | frozenset[str] = cm_config.VALID_BLOCKER_SEVERITIES) -> tuple[dict[str, Any], ...] | None:
    """Strictly parse a complete, non-truncated findings table from a blocked audit Check Run."""
    ok, declared_count = _check_run_header_matches(run, expected_lane=expected_lane, expected_pr_number=expected_pr_number, expected_verdict="blocked", norm_lane=norm_lane)
    if not ok or not isinstance(text := (run.get("output") or {}).get("text"), str) or not text or "\r" in text: return None  # noqa: E701
    lines = text.split("\n")
    if len(lines) < 5 or lines[0] != "### Findings" or lines[1] != "" or (spec := _CHECK_RUN_HEADERS.get(lines[2])) is None or lines[3] != spec[1]: return None  # noqa: E701
    cols, data_lines, blk_sevs, rows, seen_ids = spec[0], lines[4:], frozenset(blocker_severities), [], set()
    if not (1 <= len(data_lines) <= audit_publication.MAX_FINDINGS): return None  # noqa: E701
    for row in data_lines:
        if not (row.startswith("| ") and row.endswith(" |")) or len(cells := row[2:-2].split(" | ")) != cols or any(not c or c != c.strip() or "|" in c or not all(32 <= ord(ch) <= 126 for ch in c) for c in cells): return None  # noqa: E701
        fid, sev, raw_file, raw_line, title = cells[:5]
        if sev not in {"P0", "P1", "P2", "P3"} or fid in seen_ids or not audit_publication.FINDING_ID_RE.fullmatch(fid): return None  # noqa: E701
        is_blk, is_stable = sev in blk_sevs, cm_decisions.AUDIT_PUBLICATION_STABLE_ID_RE.fullmatch(fid) is not None and norm_lane(fid.split(":", 1)[0]) == expected_lane
        if (is_blk and not is_stable) or (not is_blk and not (is_stable or cm_decisions.AUDIT_PUBLICATION_DISPLAY_ID_RE.fullmatch(fid))) or len(raw_file) < 3 or not (raw_file.startswith("`") and raw_file.endswith("`")): return None  # noqa: E701
        fpath = raw_file[1:-1]
        if (fpath != audit_publication.REDACTED_PATH and (len(fpath) > audit_publication.MAX_FINDING_FILE_CHARS or ".." in fpath.split("/") or audit_publication.SAFE_RELATIVE_PATH_RE.fullmatch(fpath) is None)) or _LINE_NUM_RE.fullmatch(raw_line) is None or (line_num := int(raw_line)) > audit_publication.MAX_FINDING_LINE or len(title) > audit_publication.MAX_FINDING_TITLE_CHARS or (cols == 6 and len(cells[5]) > _MAX_CHECK_RUN_HINT_CHARS): return None  # noqa: E701
        seen_ids.add(fid)
        rows.append({"finding_id": fid, "severity": sev, "file": fpath, "line": line_num, "title": title, **({"fix_hint": cells[5]} if cols == 6 and cells[5] != "-" else {})})
    return None if (declared_count != len(rows) or not any(r["severity"] in blk_sevs for r in rows)) else tuple(rows)
def _p2_counts_from_rows(rows: Sequence[Mapping[str, Any]]) -> tuple[int, int, int, tuple[str, ...], tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
    p0, p1, p2i = sum(r["severity"] == "P0" for r in rows), sum(r["severity"] == "P1" for r in rows), [r for r in rows if r["severity"] == "P2"]
    return _FAIL_CLOSED_FINDINGS if (p0, p1, len(p2i)) == (0, 0, 0) else (p0, p1, len(p2i), tuple(r["finding_id"] for r in p2i), tuple((r["finding_id"], r["file"]) for r in p2i), tuple((r["finding_id"], r["title"]) for r in p2i))
def is_blocked_check_run_waived(run: Mapping[str, Any], *, lane: str, pr_number: int, head_sha: str, decision_records: Sequence[cm_decisions.DecisionRecord], norm_lane: Callable[[str], str], latest_base_change_at: str = "", blocker_severities: Sequence[str] | frozenset[str] = cm_config.VALID_BLOCKER_SEVERITIES) -> bool:
    blk_sevs = frozenset(blocker_severities)
    if not decision_records or not _valid_check_run_ts(run) or not _check_run_after_base_change(run, latest_base_change_at) or (rows := parse_check_run_findings(run, expected_lane=lane, expected_pr_number=pr_number, norm_lane=norm_lane, blocker_severities=blk_sevs)) is None: return False  # noqa: E701
    target = str(head_sha or "").strip().lower()
    blockers = [cm_decisions.AuditFinding(severity=r["severity"], title=r["title"], location=f"{r['file']}:{r['line']}" if r["line"] >= 1 else r["file"], detail="", lane=lane, finding_id=r["finding_id"], title_is_sanitized=True, blocking=True, head_sha=target if _FULL_SHA_RE.fullmatch(target) else "") for r in rows if r["severity"] in blk_sevs]
    return bool(blockers) and all(cm_decisions.decision_for_finding(f, decision_records) is not None for f in blockers)
def _expand_cross_pr_audit_check_runs(client: Any, slug: str, sha: str, runs: Sequence[Mapping[str, Any]], *, pr_number: int, is_trusted_check_run: Callable[[Mapping[str, Any]], bool] | None, norm_lane: Callable[[str], str], raise_on_error: bool = False) -> tuple[tuple[Mapping[str, Any], ...], bool]:
    if is_trusted_check_run is None or not (colliding := {name for r in runs if isinstance(r, Mapping) and (name := str(r.get("name") or "").strip()).startswith(_AUDIT_CHECK_PREFIX) and is_trusted_check_run(r) and norm_lane(name[len(_AUDIT_CHECK_PREFIX):]) and isinstance(out := r.get("output"), Mapping) and (tm := _CHECK_RUN_TITLE_RE.fullmatch(str(out.get("title") or ""))) is not None and int(tm.group("pr")) != pr_number}): return tuple(runs), True  # noqa: E701
    merged, seen, ok = list(runs), {r["id"] for r in runs if isinstance(r, Mapping) and type(r.get("id")) is int}, True
    for cname in sorted(colliding):
        if raise_on_error: extra = client.list_check_runs(slug, sha, check_name=cname, filter_mode="all")  # noqa: E701
        else:
            try: extra = _safe_api(client.list_check_runs, slug, sha, check_name=cname, filter_mode="all")  # noqa: E701
            except TypeError: extra = None  # noqa: E701
        if extra is None: ok = False; continue  # noqa: E701, E702
        for er in extra:
            if isinstance(er, Mapping) and (type(er.get("id")) is not int or er["id"] not in seen) and (((etm := _CHECK_RUN_TITLE_RE.fullmatch(etitle := str(er["output"].get("title") or "") if isinstance(er.get("output"), Mapping) else "")) is not None and int(etm.group("pr")) == pr_number) or ((str(er.get("status") or "").lower() != "completed" or str(er.get("conclusion") or "").lower() != "success") and is_trusted_check_run(er) and ((epm := re.match(r"^PR #(\d{1,10})\b", etitle)) is None or int(epm.group(1)) == pr_number))):
                if type(er.get("id")) is int: seen.add(er["id"])  # noqa: E701
                merged.append(er)
    return tuple(merged), ok
def _latest_trusted_check_runs(check_runs: Sequence[Mapping[str, Any]], *, target_sha: str | None, is_trusted_check_run: Callable[[Mapping[str, Any]], bool], norm_lane: Callable[[str], str], expected_pr_number: int | None = None) -> dict[tuple[str, str], tuple[tuple[str, int, int], Mapping[str, Any]]]:
    latest: dict[tuple[str, str], tuple[tuple[str, int, int], Mapping[str, Any]]] = {}
    for idx, run in enumerate(check_runs):
        if not isinstance(run, Mapping) or not (name := str(run.get("name") or "").strip()).startswith(_AUDIT_CHECK_PREFIX) or not is_trusted_check_run(run): continue  # noqa: E701
        if expected_pr_number is not None and isinstance(out := run.get("output"), Mapping) and (tm := _CHECK_RUN_TITLE_RE.fullmatch(str(out.get("title") or ""))) is not None and int(tm.group("pr")) != expected_pr_number: continue  # noqa: E701
        rsha = str(run.get("head_sha") or "").strip().lower()
        slot_sha = (target_sha if (not rsha or rsha == target_sha) else "") if target_sha is not None else (rsha if _FULL_SHA_RE.fullmatch(rsha) else "")
        if not slot_sha or not (lane := norm_lane(name[len(_AUDIT_CHECK_PREFIX):])): continue  # noqa: E701
        cand_key = (str(run.get("started_at") or "").strip(), run.get("id") if type(run.get("id")) is int else 0, idx)
        if _is_newer_check_run(cand_key, latest[(slot_sha, lane)][0] if (slot_sha, lane) in latest else None): latest[(slot_sha, lane)] = (cand_key, run)  # noqa: E701
    return latest
def structured_blocked_check_run_lanes(snapshot: Any, *, is_trusted_check_run: Callable[[Mapping[str, Any]], bool], norm_lane: Callable[[str], str], blocker_severities: Sequence[str] | frozenset[str] = cm_config.VALID_BLOCKER_SEVERITIES) -> frozenset[str]:
    latest = _latest_trusted_check_runs(snapshot.check_runs, target_sha=snapshot.head_sha.lower(), is_trusted_check_run=is_trusted_check_run, norm_lane=norm_lane, expected_pr_number=snapshot.pr_number)
    return frozenset(lane for (_sha, lane), (_k, run) in latest.items() if _valid_check_run_ts(run) and _check_run_after_base_change(run, snapshot.latest_base_change_at) and parse_check_run_findings(run, expected_lane=lane, expected_pr_number=snapshot.pr_number, norm_lane=norm_lane, blocker_severities=blocker_severities) is not None)
def _timeline_head_shas(timeline: Sequence[Mapping[str, Any]], *, head_sha: str, latest_base_change_at: str) -> list[str]:
    if latest_base_change_at == "__unknown__": return []  # noqa: E701
    shas: list[str] = []
    for ev in timeline:
        if not isinstance(ev, Mapping): continue  # noqa: E701
        kind = str(ev.get("event") or "").strip().lower()
        if kind in {"base_ref_changed", "automatic_base_change_succeeded", "base_ref_force_pushed"}: shas.clear(); continue  # noqa: E701, E702
        if latest_base_change_at and str(ev.get("created_at") or "").strip() and not _after_base_change(ev, latest_base_change_at): continue  # noqa: E701
        cand = str(ev.get("sha") or "").strip().lower() if kind == "committed" else ((str(after.get("sha") or after.get("id") or "") if isinstance(after := ev.get("after_commit"), Mapping) else str(after or "")).strip().lower() or str(ev.get("commit_id") or "").strip().lower() if kind == "head_ref_force_pushed" else (str(ev.get("commit_id") or "").strip().lower() if kind == "head_ref_restored" else ""))
        if _FULL_SHA_RE.fullmatch(cand):
            if shas and shas[-1] == cand: continue  # noqa: E701
            if cand in shas: return []  # noqa: E701
            shas.append(cand)
    return [] if (head_sha in shas and shas[-1] != head_sha) else (shas if head_sha in shas else [*shas, head_sha])

def collect_check_run_p2_history_evidence(client: Any, slug: str, *, pr_number: int, head_sha: str, base_branch: str, repo_private: bool | None, labels: Sequence[str], check_runs: Sequence[Mapping[str, Any]], timeline: Sequence[Mapping[str, Any]], repo_policy: RepoPolicy | None, is_trusted_check_run: Callable[[Mapping[str, Any]], bool], is_internal_check: Callable[..., bool], housekeeping_re: re.Pattern[str], passing_conclusions: frozenset[str], norm_builder: Callable[[str], str], norm_product: Callable[[str], str], recognized_builders: frozenset[str], verify_hk: Callable[[Mapping[str, Any], str, frozenset[str] | None], tuple[str | None, bool, bool]] | None = None, base_touched_paths: frozenset[str] | None = None, diff_provider: Callable[[str, str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None] | None = None, latest_base_change_at: str = "", current_ci_passed: bool | None = None, collect_below_limit: bool = False) -> tuple[dict[tuple[str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]]], dict[str, bool], tuple[Mapping[str, Any], ...]]:
    if repo_policy is None or repo_policy.p2_round_limit is None or repo_policy.p2_round_limit > 48 or (repo_private is not False and diff_provider is None) or current_ci_passed is False: return {}, {}, ()  # noqa: E701
    if current_ci_passed is None:
        if not repo_policy.ci_required:
            if not _check_historical_ci_passed(client, slug, head_sha, pr_number=pr_number, base_branch=base_branch, is_internal_check=is_internal_check, housekeeping_re=housekeeping_re, passing_conclusions=passing_conclusions, verify_hk=verify_hk, touched_paths=base_touched_paths, check_runs=check_runs, ci_required=False): return {}, {}, ()  # noqa: E701
        else:
            head_ci = [r for r in check_runs if isinstance(r, Mapping) and not ((rs := str(r.get("head_sha") or "").strip().lower()) and rs != head_sha.lower()) and not is_internal_check(str(r.get("name") or "").strip(), app_slug=(str(r["app"].get("slug") or "") if isinstance(r.get("app"), Mapping) else None), is_check_run=True)]
            if not (any(str(r.get("status") or "").lower() == "completed" and str(r.get("conclusion") or "").lower() == "success" for r in head_ci) and all(str(r.get("status") or "").lower() == "completed" and str(r.get("conclusion") or "").lower() in passing_conclusions for r in head_ci)): return {}, {}, ()  # noqa: E701
    target, blocked_lanes, has_p2_head, head_order_items, order_items, hist_runs = head_sha.lower(), set(), False, [], [], []
    for (_s, lane), ((_st, rid, idx), run) in _latest_trusted_check_runs(check_runs, target_sha=target, is_trusted_check_run=is_trusted_check_run, norm_lane=norm_product, expected_pr_number=pr_number).items():
        if not _check_run_after_base_change(run, latest_base_change_at): continue  # noqa: E701
        rows = parse_check_run_findings(run, expected_lane=lane, expected_pr_number=pr_number, norm_lane=norm_product)
        is_pass = rows is None and _check_run_header_matches(run, expected_lane=lane, expected_pr_number=pr_number, expected_verdict="pass", norm_lane=norm_product)[0]
        if (rows is not None or is_pass) and (pts := p2_cap._parse_timestamp(_check_run_timestamp(run)))[0] == 1: head_order_items.append((lane, (target, (pts, rid, idx))))  # noqa: E701
        if rows is not None:
            blocked_lanes.add(lane)
            if (counts := _p2_counts_from_rows(rows))[:2] == (0, 0) and counts[2] > 0: has_p2_head = True  # noqa: E701
    if not has_p2_head or (req_info := required_p2_lanes(labels, blocked_head_lanes=blocked_lanes, norm_builder=norm_builder, norm_product=norm_product, recognized_builders=recognized_builders)) is None:
        return {}, {}, ()
    min_rounds = 1 if collect_below_limit else _min_p2_eval_rounds(repo_policy, req_info[0])
    order_items.extend(it for ln, it in head_order_items if ln in req_info[0])
    cap = min(48, max(24, repo_policy.p2_round_limit * 4))
    if not (full_tl := _timeline_head_shas(timeline, head_sha=target, latest_base_change_at=latest_base_change_at)): return {}, {}, ()  # noqa: E701
    cand_shas, bad_shas, bad_ts, runs_by_sha = full_tl[-cap:], set(), {}, {}
    all_hist_shas = [s for s in cand_shas if s != target]
    hist_scope = set(all_hist_shas) | {target}
    if len(hist_scope) < min_rounds: return {}, {}, ()  # noqa: E701
    order_items, hist_audit_shas = [it for it in order_items if it[0] in hist_scope], set()
    for rsha in all_hist_shas:
        if rsha == target: continue  # noqa: E701
        exp_runs, exp_ok = (None, False) if (runs := _safe_api(client.list_check_runs, slug, rsha)) is None else _expand_cross_pr_audit_check_runs(client, slug, rsha, runs, pr_number=pr_number, is_trusted_check_run=is_trusted_check_run, norm_lane=norm_product)
        if not exp_ok or exp_runs is None:
            bad_shas.add(rsha)
            continue
        runs_by_sha[rsha] = exp_runs
        for (_s, lane), ((_st, rid, idx), run) in _latest_trusted_check_runs(runs_by_sha[rsha], target_sha=rsha, is_trusted_check_run=is_trusted_check_run, norm_lane=norm_product, expected_pr_number=pr_number).items():
            if lane not in req_info[0]: continue  # noqa: E701
            after_bc, pts = _check_run_after_base_change(run, latest_base_change_at), p2_cap._parse_timestamp(_check_run_timestamp(run))
            if not after_bc:
                continue
            hist_audit_shas.add(rsha)
            is_pass = _check_run_header_matches(run, expected_lane=lane, expected_pr_number=pr_number, expected_verdict="pass", norm_lane=norm_product)[0]
            is_parsed_blk = not is_pass and parse_check_run_findings(run, expected_lane=lane, expected_pr_number=pr_number, norm_lane=norm_product) is not None
            hist_runs.append(run if str(run.get("head_sha") or "").strip().lower() == rsha else {**run, "head_sha": rsha})
            if pts[0] == 1 and (is_pass or is_parsed_blk): order_items.append((rsha, (pts, rid, idx)))  # noqa: E701
            else:
                bad_shas.add(rsha)
                if pts[0] == 1: bad_ts[rsha] = max(bad_ts[rsha], pts) if rsha in bad_ts else pts  # noqa: E701
    if len(ordered := _order_shas_to_head(order_items, target)) < min_rounds: return {}, {}, tuple(hist_runs)  # noqa: E701
    ordered_set, tl_pos, sha_ts, sha_max_ts = set(ordered), {sha: i for i, sha in enumerate(cand_shas)}, {}, {}
    for s, (pts, *_r) in order_items: sha_ts[s], sha_max_ts[s] = (min(sha_ts[s], pts) if s in sha_ts else pts), (max(sha_max_ts[s], pts) if s in sha_max_ts else pts)  # noqa: E701
    bad_shas.update(s for s in hist_audit_shas if s not in ordered_set or (s in sha_max_ts and sha_max_ts[s] > sha_ts[target]))
    if any(b not in bad_ts and b not in tl_pos for b in bad_shas): return {}, {}, tuple(hist_runs)  # noqa: E701
    max_bad_tl = max((tl_pos[b] for b in bad_shas if b in tl_pos), default=-1)
    max_bad_ts = max((bad_ts[b] for b in bad_shas if b not in tl_pos and b in bad_ts), default=None)
    diffs, reset_idx, max_seen_ts, max_seen_tl = {}, 0, sha_max_ts.get(ordered[0], (1, 0.0)), tl_pos.get(ordered[0], -1)
    for idx in range(1, len(ordered)):
        prev_s, cur_s = ordered[idx - 1], ordered[idx]
        bad_prev = prev_s in bad_shas or (max_bad_ts is not None and sha_ts.get(prev_s, (1, 0.0)) <= max_bad_ts) or (max_bad_tl >= 0 and tl_pos.get(prev_s, -1) <= max_bad_tl)
        bad_cur = cur_s in bad_shas or (max_bad_ts is not None and sha_ts.get(cur_s, (1, 0.0)) <= max_bad_ts) or (max_bad_tl >= 0 and tl_pos.get(cur_s, -1) <= max_bad_tl)
        oo_ts, oo_tl = max_seen_ts > sha_ts.get(cur_s, (1, float("inf"))), cur_s in tl_pos and max_seen_tl > tl_pos[cur_s]
        max_seen_ts, max_seen_tl = max(max_seen_ts, sha_max_ts.get(cur_s, (1, 0.0))), max(max_seen_tl, tl_pos.get(cur_s, -1))
        if bad_prev or bad_cur or oo_ts or oo_tl:
            reset_idx = idx + (1 if (bad_cur or oo_ts or oo_tl) else 0); continue  # noqa: E702
        cmp_res = (_norm_diff_pair(_safe_api(diff_provider, slug, ordered[idx - 1], ordered[idx])) if diff_provider is not None else None) or (_safe_api(client.compare_commits_metadata, slug, ordered[idx - 1], ordered[idx], repo_private=repo_private) if repo_private is False else None)
        reset_idx = idx if cmp_res is None else (diffs.__setitem__((ordered[idx - 1], ordered[idx]), cmp_res) or reset_idx)
    if len(verified := ordered[reset_idx:]) < min_rounds:
        return diffs, {}, tuple(hist_runs)
    verified_set, touched = set(verified), None if base_touched_paths is None else (base_touched_paths | frozenset(p.lower() for cf, rf in diffs.values() for p in (*cf, *(x for pair in rf for x in pair))))
    ci_map = {sha: (sha in runs_by_sha and _check_historical_ci_passed(client, slug, sha, pr_number=pr_number, base_branch=base_branch, is_internal_check=is_internal_check, housekeeping_re=housekeeping_re, passing_conclusions=passing_conclusions, verify_hk=verify_hk, touched_paths=touched, check_runs=runs_by_sha[sha], ci_required=repo_policy.ci_required)) for sha in verified if sha != target}
    return diffs, ci_map, tuple(r for r in hist_runs if (s := str(r.get("head_sha") or "").strip().lower()) in verified_set or s in bad_shas)

def effective_snapshot_blocker_severities(snapshot: Any, changed_paths: Sequence[str] | None = None) -> tuple[str, ...]:
    base = snapshot.repo_policy.blocker_severities if snapshot.repo_policy is not None else cm_config.VALID_BLOCKER_SEVERITIES
    if "P2" in base or snapshot.changed_files_incomplete or changed_paths is None or not snapshot.default_branch or snapshot.base_ref != snapshot.default_branch:
        return cm_config.VALID_BLOCKER_SEVERITIES
    prof = snapshot.repo_policy.policy_profile if snapshot.repo_policy is not None else None
    _, eff, _ = cm_config.resolve_live_blocker_policy(prof, None, frozenset(base), changed_paths)
    return tuple(s for s in cm_config.VALID_BLOCKER_SEVERITIES if s in eff)


def collect_publication_signals(snapshot: Any, *, exact_head_verdicts: Mapping[str, str], collect_p2_history: bool, norm_lane: Callable[[str], str], allow_solo_owner_self: bool = False, repo_owner: str = "", allow_solo_org: bool = False, is_trusted_check_run: Callable[[Mapping[str, Any]], bool] | None = None, blocker_severities: Sequence[str] | frozenset[str] | None = None) -> tuple[frozenset[str], bool, tuple[P2RoundEntry, ...], frozenset[str]]:
    target_sha, owners = snapshot.head_sha.lower(), merge_decision_authorities(snapshot.repo_policy.owner_logins if snapshot.repo_policy is not None else (), snapshot.owner_logins)
    blk_sevs = tuple(blocker_severities) if blocker_severities is not None else (snapshot.repo_policy.blocker_severities if snapshot.repo_policy is not None else cm_config.VALID_BLOCKER_SEVERITIES)
    comment_records, protected_waived = collect_trusted_decisions(snapshot.comments, authorities=effective_decision_authorities(snapshot, owners=owners), owner_authorities=owners, head_sha=target_sha, pr_author=snapshot.author, base_ref=snapshot.base_ref, base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at, allow_solo_owner_self=allow_solo_owner_self, repo_owner=repo_owner, allow_solo_org=allow_solo_org)
    cp_records, cp_resolves = collect_control_plane_decisions(snapshot, allow_solo_owner_self=allow_solo_owner_self, allow_solo_org=allow_solo_org)
    decision_records = (*comment_records, *cp_records)
    protected_waived = protected_waived or ("protected_path" in cp_resolves)
    waived_lanes: set[str] = set()
    pub_blocked_lanes: set[str] = set()
    p2_entries: list[P2RoundEntry] = []
    if is_trusted_check_run is not None:
        cr_head = _latest_trusted_check_runs(snapshot.check_runs, target_sha=target_sha, is_trusted_check_run=is_trusted_check_run, norm_lane=norm_lane, expected_pr_number=snapshot.pr_number)
        cr_hist = _latest_trusted_check_runs((*(getattr(snapshot, "p2_historical_check_runs", ()) or ()), *(r for r in snapshot.check_runs if isinstance(r, Mapping) and str(r.get("head_sha") or "").strip().lower() not in {"", target_sha})), target_sha=None, is_trusted_check_run=is_trusted_check_run, norm_lane=norm_lane, expected_pr_number=snapshot.pr_number) if collect_p2_history else {}
        for (rsha, lane), ((_st, rid, idx), run) in (*cr_hist.items(), *cr_head.items()):
            is_fail, ts = (str(run.get("status") or "").lower() == "completed" and str(run.get("conclusion") or "").lower() == "failure"), _valid_check_run_ts(run)
            if rsha == target_sha and is_fail:
                if is_blocked_check_run_waived(run, lane=lane, pr_number=snapshot.pr_number, head_sha=target_sha, decision_records=decision_records, norm_lane=norm_lane, latest_base_change_at=snapshot.latest_base_change_at, blocker_severities=blk_sevs):
                    if exact_head_verdicts.get(lane) == "pass":
                        waived_lanes.add(lane)
                        if collect_p2_history and ts: p2_entries.append(P2RoundEntry(rsha, lane, "pass", 0, 0, 0, (), (), (), ts, rid, idx))  # noqa: E701
                    continue
                if ts and _check_run_after_base_change(run, snapshot.latest_base_change_at) and (rows := parse_check_run_findings(run, expected_lane=lane, expected_pr_number=snapshot.pr_number, norm_lane=norm_lane, blocker_severities=blk_sevs)) is not None:
                    pub_blocked_lanes.add(lane)
                    if collect_p2_history: p2_entries.append(P2RoundEntry(rsha, lane, "blocked", *_p2_counts_from_rows(rows), ts, rid, idx))  # noqa: E701
                elif collect_p2_history: p2_entries.append(P2RoundEntry(rsha, lane, "blocked", *_FAIL_CLOSED_FINDINGS, ts or "1970-01-01T00:00:01Z", rid, idx))  # noqa: E701
            elif collect_p2_history and _check_run_after_base_change(run, snapshot.latest_base_change_at):
                if ts and _check_run_header_matches(run, expected_lane=lane, expected_pr_number=snapshot.pr_number, expected_verdict="pass", norm_lane=norm_lane)[0]: p2_entries.append(P2RoundEntry(rsha, lane, "pass", 0, 0, 0, (), (), (), ts, rid, idx))  # noqa: E701
                elif ts and is_fail and (rows := parse_check_run_findings(run, expected_lane=lane, expected_pr_number=snapshot.pr_number, norm_lane=norm_lane, blocker_severities=blk_sevs)) is not None: p2_entries.append(P2RoundEntry(rsha, lane, "blocked", *_p2_counts_from_rows(rows), ts, rid, idx))  # noqa: E701
                else: p2_entries.append(P2RoundEntry(rsha, lane, "blocked", *_FAIL_CLOSED_FINDINGS, ts or "1970-01-01T00:00:01Z", rid, idx))  # noqa: E701
    return frozenset(waived_lanes), protected_waived, tuple(p2_entries), frozenset(pub_blocked_lanes)


class RepoPolicyManager:
    """Thread-safe repository policy cache, SQLite persistence, and default-branch auto-read resolver.

    Lock ordering invariant: always acquires ``runtime.policy_lock`` before
    ``runtime.checkpoint_lock`` (via ``clear_repo_etags`` / ``invalidate_poll_freshness``);
    never the reverse.
    """

    def __init__(
        self,
        *,
        runtime: ReconcilerRuntime,
        client: Any,
        checkpoint: Any,
        clock: Callable[[], float],
        policy_auto_read_ttl_seconds: float,
        invalidate_poll_freshness: Callable[[str], None],
    ) -> None:
        self._runtime = runtime
        self._client = client
        self._checkpoint = checkpoint
        self._clock = clock
        self._policy_auto_read_ttl_seconds = float(policy_auto_read_ttl_seconds)
        self._invalidate_poll_freshness = invalidate_poll_freshness

    def attach_state_store(self, state_store: GateStateStore | None) -> None:
        from .state_store import GateStateStore

        if state_store is not None and not isinstance(state_store, GateStateStore):
            raise TypeError("state_store must be a GateStateStore")
        with self._runtime.policy_lock:
            self._runtime.state_store = state_store

    def clear_repo_etags(self, slug: str) -> None:
        prefix = f"/repos/{slug}/"
        if (etag_lock := getattr(self._client, "_etag_lock", None)) is not None and isinstance(
            etags := getattr(self._client, "_etags", None), dict
        ):
            with etag_lock:
                for key in [key for key in etags if key.lower().startswith(prefix)]:
                    etags.pop(key, None)
        with self._runtime.checkpoint_lock:
            for key in [key for key in self._checkpoint.etags if key.lower().startswith(prefix)]:
                self._checkpoint.etags.pop(key, None)

    def is_policy_auto_read_enabled(self) -> bool:
        return bool(
            getattr(self._client, "allow_policy_auto_read", False)
            or getattr(self._client, "allow_private_policy_read", False)
        )

    def auto_read_privacy_ok(self, repo_private: bool | None) -> bool:
        return bool(getattr(self._client, "allow_private_policy_read", False)) or repo_private is False

    @staticmethod
    def branch_tag(branch: str) -> str:
        return hashlib.sha256(f"v{POLICY_PROJECTION_VERSION}:{branch}".encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def auto_read_actor_tag(updated_by: object) -> tuple[bool, str]:
        actor = str(updated_by or "")
        if actor == "github_api_auto_read" or actor.startswith("github_api_auto_read:"):
            return True, (actor.split(":", 1)[1] if ":" in actor else "")
        return False, ""

    def is_auto_read_expired(self, cached_at: float | None) -> bool:
        return cached_at is None or (self._clock() - cached_at) >= self._policy_auto_read_ttl_seconds

    def drop_mem_policy_locked(self, slug: str) -> None:
        self._runtime.repo_policies.pop(slug, None)
        self._runtime.policy_branches.pop(slug, None)
        self._runtime.policy_cached_at.pop(slug, None)

    def evict_store_policy_locked(self, slug: str, *, auto_read_only: bool) -> Exception | None:
        from .state_store import GateStateStoreError

        store = self._runtime.state_store
        if store is None:
            return None
        try:
            deleted = store.delete_repo_policy(slug, auto_read_only=auto_read_only)
            if (
                auto_read_only
                and not deleted
                and (actor := store.get_repo_policy_actor(slug)) is not None
                and not self.auto_read_actor_tag(actor)[0]
            ):
                self.drop_mem_policy_locked(slug)
                self._runtime.pinned_policy_repos.add(slug)
                self._runtime.policy_generations[slug] = self._runtime.policy_generations.get(slug, 0) + 1
                self.clear_repo_etags(slug)
                self._invalidate_poll_freshness(slug)
            self._runtime.dirty_store_policy_repos.discard(slug)
            return None
        except (GateStateStoreError, sqlite3.Error) as exc:
            self._runtime.dirty_store_policy_repos.add(slug)
            return exc

    def load_policy_from_store_locked(
        self,
        slug: str,
        *,
        fail_closed: bool,
        default_branch: str = "",
        repo_private: bool | None = None,
    ) -> RepoPolicy | None:
        from .state_store import GateStateStoreError

        store = self._runtime.state_store
        if store is None:
            return None
        if slug in self._runtime.dirty_store_policy_repos:
            if self.evict_store_policy_locked(slug, auto_read_only=True) is not None:
                return RepoPolicy(policy_error="repo_policy_invalid") if fail_closed else None
            if slug not in self._runtime.pinned_policy_repos:
                return None
            self._runtime.dirty_store_policy_repos.discard(slug)
        try:
            stored = store.get_repo_policy(slug)
        except (GateStateStoreError, sqlite3.Error):
            if self.is_policy_auto_read_enabled() and slug not in self._runtime.pinned_policy_repos:
                try:
                    if store.delete_repo_policy(slug, auto_read_only=True):
                        return None
                except (GateStateStoreError, sqlite3.Error):
                    pass
            return RepoPolicy(policy_error="repo_policy_invalid") if fail_closed else None
        if stored is None:
            return None
        is_auto, stored_tag = self.auto_read_actor_tag(stored.get("updated_by"))
        if is_auto:
            if (
                slug in self._runtime.pinned_policy_repos
                or not self.is_policy_auto_read_enabled()
                or not self.auto_read_privacy_ok(repo_private)
            ):
                return None
            if self.is_auto_read_expired(float(stored["updated_at"])) or (
                default_branch and stored_tag != self.branch_tag(default_branch)
            ):
                self.evict_store_policy_locked(slug, auto_read_only=True)
                return None
        parsed = parse_repo_policy_projection(stored["policy"])
        if parsed.policy_error is not None:
            if is_auto and self.is_policy_auto_read_enabled():
                self.evict_store_policy_locked(slug, auto_read_only=True)
                return None
            return parsed if fail_closed else None
        self._runtime.repo_policies[slug] = parsed
        if not is_auto:
            self._runtime.pinned_policy_repos.add(slug)
        else:
            self._runtime.policy_branches[slug] = stored_tag
            self._runtime.policy_cached_at[slug] = float(stored["updated_at"])
        return parsed

    def persist_policy_to_store_locked(
        self,
        slug: str,
        policy: RepoPolicy,
        projection: Mapping[str, Any],
        *,
        branch_tag: str,
        actor: str,
        now_ts: float,
    ) -> RepoPolicy:
        from .state_store import GateStateStoreCorruptError, GateStateStoreError

        store = self._runtime.state_store
        if store is not None:
            try:
                saved = store.upsert_repo_policy(
                    slug, projection, updated_by=actor, now=now_ts, preserve_pinned=True
                )
                self._runtime.dirty_store_policy_repos.discard(slug)
            except (GateStateStoreError, sqlite3.Error) as exc:
                return (
                    RepoPolicy(policy_error="repo_policy_invalid")
                    if isinstance(exc, GateStateStoreCorruptError)
                    else policy
                )
            if not self.auto_read_actor_tag(saved.get("updated_by"))[0]:
                synced = parse_repo_policy_projection(saved["policy"])
                if synced.policy_error is not None:
                    return synced
                self.drop_mem_policy_locked(slug)
                self._runtime.repo_policies[slug] = synced
                self._runtime.pinned_policy_repos.add(slug)
                return synced
        self._runtime.repo_policies[slug] = policy
        self._runtime.policy_branches[slug] = branch_tag
        self._runtime.policy_cached_at[slug] = now_ts
        return policy

    def get_repo_policy(self, repo: str) -> RepoPolicy | None:
        slug, known_meta = normalize_repo_slug(repo), getattr(self._client, "_known_repo_meta", None)
        repo_private = known_meta(slug)[1] if callable(known_meta) else None
        with self._runtime.policy_lock:
            if slug in self._runtime.repo_policies:
                if slug not in self._runtime.pinned_policy_repos and not self.auto_read_privacy_ok(repo_private):
                    return None
                return self._runtime.repo_policies[slug]
            return self.load_policy_from_store_locked(slug, fail_closed=False, repo_private=repo_private)

    def set_repo_policy(self, repo: str, policy: RepoPolicy) -> None:
        from .state_store import GateStateStoreError

        if not isinstance(policy, RepoPolicy) or policy.policy_error is not None:
            raise ValueError("policy must be a valid RepoPolicy without policy_error")
        slug = self._client.allowlist.assert_allowed(repo)
        with self._runtime.policy_lock:
            store = self._runtime.state_store
            try:
                row = store.get_repo_policy(slug) if store is not None else None
            except (GateStateStoreError, sqlite3.Error):
                row = None
            if (
                row is not None
                and (info := self.auto_read_actor_tag(row.get("updated_by")))[0]
                and parse_repo_policy_projection(row["policy"]) == policy
            ):
                if (
                    slug in self._runtime.pinned_policy_repos
                    or not self.is_policy_auto_read_enabled()
                    or self.is_auto_read_expired(float(row["updated_at"]))
                ):
                    return
                self._runtime.repo_policies[slug] = policy
                self._runtime.policy_branches[slug] = info[1]
                self._runtime.policy_cached_at[slug] = float(row["updated_at"])
                self._runtime.pinned_policy_repos.discard(slug)
            else:
                self.drop_mem_policy_locked(slug)
                self._runtime.repo_policies[slug] = policy
                self._runtime.pinned_policy_repos.add(slug)
            self._runtime.policy_generations[slug] = self._runtime.policy_generations.get(slug, 0) + 1
            self._runtime.dirty_store_policy_repos.discard(slug)
            self.clear_repo_etags(slug)
            self._invalidate_poll_freshness(slug)

    def invalidate_repo_policy(self, repo: str, *, auto_read_only: bool = False) -> bool:
        slug = self._client.allowlist.assert_allowed(repo)
        with self._runtime.policy_lock:
            if auto_read_only and (
                not self.is_policy_auto_read_enabled() or slug in self._runtime.pinned_policy_repos
            ):
                return False
            store_err = self.evict_store_policy_locked(slug, auto_read_only=auto_read_only)
            if auto_read_only and slug in self._runtime.pinned_policy_repos:
                return False
            self.drop_mem_policy_locked(slug)
            if not auto_read_only:
                self._runtime.pinned_policy_repos.discard(slug)
            self._runtime.policy_generations[slug] = self._runtime.policy_generations.get(slug, 0) + 1
            self.clear_repo_etags(slug)
            self._invalidate_poll_freshness(slug)
        if store_err is not None:
            raise store_err
        return True

    def resolve_repo_policy(
        self,
        slug: str,
        default_branch: str | None = None,
        *,
        repo_private: bool | None = None,
        halt_on_unauthorized: bool = True,
        allow_retry: bool = True,
    ) -> RepoPolicy | None:
        slug, known_meta = normalize_repo_slug(slug), getattr(self._client, "_known_repo_meta", None)
        branch = str(default_branch or "").strip() or (known_meta(slug)[0] if callable(known_meta) else "") or ""
        branch_tag = self.branch_tag(branch) if branch else ""
        for _attempt in range(2):
            with self._runtime.policy_lock:
                if slug in self._runtime.repo_policies:
                    if slug in self._runtime.pinned_policy_repos:
                        return self._runtime.repo_policies[slug]
                    if not self.auto_read_privacy_ok(repo_private):
                        self.drop_mem_policy_locked(slug)
                    elif self.is_auto_read_expired(self._runtime.policy_cached_at.get(slug)) or (
                        bool(branch_tag) and self._runtime.policy_branches.get(slug) != branch_tag
                    ):
                        self.drop_mem_policy_locked(slug)
                        self.evict_store_policy_locked(slug, auto_read_only=True)
                    else:
                        return self._runtime.repo_policies[slug]
                if (
                    from_db := self.load_policy_from_store_locked(
                        slug, fail_closed=True, default_branch=branch, repo_private=repo_private
                    )
                ) is not None:
                    return from_db
                if not getattr(self._client, "allow_single_file_config_read", False):
                    return None
                auto_read = self.is_policy_auto_read_enabled()
                gen = self._runtime.policy_generations.get(slug, 0)
            if auto_read and not self.auto_read_privacy_ok(repo_private):
                return RepoPolicy(policy_error="repo_policy_private_config_required")
            if not branch:
                return RepoPolicy(policy_error="repo_policy_invalid")
            try:
                if not halt_on_unauthorized or not allow_retry:
                    fetched = self._client.get_default_branch_policy_text(
                        slug,
                        branch,
                        repo_private=repo_private,
                        halt_on_unauthorized=halt_on_unauthorized,
                        allow_retry=allow_retry,
                    )
                else:
                    fetched = self._client.get_default_branch_policy_text(
                        slug, branch, repo_private=repo_private
                    )
                if not auto_read:
                    return (
                        RepoPolicy(policy_error="repo_policy_not_found")
                        if fetched is None
                        else parse_repo_policy_text(fetched[0])
                    )
            except PermissionProfileError:
                return RepoPolicy(
                    policy_error=(
                        "repo_policy_private_config_required"
                        if repo_private is not False
                        else "repo_policy_invalid"
                    )
                )
            except GitHubAPIError as exc:
                if exc.status in {403, 404}:
                    return RepoPolicy(
                        policy_error=(
                            "repo_policy_read_forbidden"
                            if exc.status == 403
                            else "repo_policy_not_found"
                        )
                    )
                raise
            except (ValueError, UnicodeError):
                return RepoPolicy(policy_error="repo_policy_invalid")
            if fetched is None:
                return RepoPolicy(policy_error="repo_policy_not_found")
            policy = parse_repo_policy_text(text := fetched[0])
            if policy.policy_error is not None:
                return policy
            try:
                projection = export_repo_policy_projection(text)
            except ValueError:
                return RepoPolicy(policy_error="repo_policy_invalid")
            now_ts, actor = self._clock(), f"github_api_auto_read:{branch_tag}"
            with self._runtime.policy_lock:
                if slug in self._runtime.pinned_policy_repos and slug in self._runtime.repo_policies:
                    return self._runtime.repo_policies[slug]
                if self._runtime.policy_generations.get(slug, 0) != gen:
                    continue
                if slug in self._runtime.repo_policies:
                    if (
                        self._runtime.policy_branches.get(slug) == branch_tag
                        and not self.is_auto_read_expired(self._runtime.policy_cached_at.get(slug))
                        and self.auto_read_privacy_ok(repo_private)
                    ):
                        return self._runtime.repo_policies[slug]
                    continue
                return self.persist_policy_to_store_locked(
                    slug, policy, projection, branch_tag=branch_tag, actor=actor, now_ts=now_ts
                )
        return RepoPolicy(policy_error="repo_policy_invalidated")
