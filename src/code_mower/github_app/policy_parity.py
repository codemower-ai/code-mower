"""Hosted Cloud Gate policy parity helpers (#1159, #1300)."""
from __future__ import annotations
import base64, hashlib, json, os, re, shlex  # noqa: E401
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import make_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple
from .. import audit_publication, config as cm_config, decisions as cm_decisions, p2_cap, vendor_families
from .. import audit_labeler_lib, auto_approve as cm_auto_approve, policy_profiles, policy_spec, pr_ops
from .auth import GitHubAppAuthError, InstallationPermissionError, InstallationRevokedError, MutationsHaltedError, RepositoryNotAllowedError
from .client import GitHubAPIError
_FULL_SHA_RE, _PROTECTED_PATH_TARGETS, _FORBIDDEN_GRAD_AUTHORS, _FAIL_CLOSED_FINDINGS, _FATAL_ERRORS = re.compile(r"^[0-9a-f]{40}$"), frozenset({"protected_path", "protected-path", "protected_paths", "protected-paths"}), frozenset({"github-actions", "github-actions[bot]"}), (1, 0, 0, (), (), ()), (InstallationRevokedError, InstallationPermissionError, MutationsHaltedError, RepositoryNotAllowedError)
P2RoundEntry = NamedTuple("P2RoundEntry", [("head_sha", str), ("lane", str), ("verdict", str), ("p0", int), ("p1", int), ("p2", int), ("finding_ids", tuple[str, ...]), ("finding_files", tuple[tuple[str, str], ...]), ("finding_titles", tuple[tuple[str, str], ...]), ("timestamp", str), ("comment_id", int), ("order_index", int)])
AutoMergePolicy = policy_spec.AutoMergePolicy
RepoPolicy = make_dataclass("RepoPolicy", [("p2_round_limit", int | None, None), ("p2_limit_require_owner", bool, False), ("protected_paths", tuple[str, ...], cm_config.DEFAULT_PROTECTED_PATHS), ("decision_authorities", tuple[str, ...], ()), ("owner_logins", tuple[str, ...], ()), ("gate_publisher", str, cm_config.DEFAULT_GATE_PUBLISHER), ("gate_publisher_explicit", bool, False), ("from_default_branch_config", bool, False), ("policy_error", str | None, None),
    ("pr_ops_config", Mapping[str, Any] | None, None), ("auto_approve", cm_auto_approve.AutoApprovePolicy | None, None),
    ("max_pr_lines", int | None, None), ("max_pr_files", int | None, None),
    ("auto_merge", AutoMergePolicy, AutoMergePolicy()), ("blocker_severities", tuple[str, ...], cm_config.VALID_BLOCKER_SEVERITIES), ("docs_only_severities", tuple[str, ...] | None, None), ("policy_profile", str | None, None), ("p2_followup_issue", str | int | None, None)], frozen=True)
_ROOT_EXACT_DOCS, _DOCS_ONLY_ALLOWED_STATUSES = frozenset({"LICENSE", "NOTICE"}), frozenset({"added", "modified"})
_PR_SIZE_KEYS, _PR_SIZE_TARGETS = ("max_pr_lines", "max_pr_files"), frozenset({"pr_size", "pr-size", "pr_size_exceeded", "max_pr_lines", "max_pr_files"})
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
        if type(raw.get("version")) in {int, str} and raw.get("version") in {1, "1"}:
            return _policy_from_config(raw)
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
    # code-mower.yml forbids P3 in audit.blocker_severities (cm_config.VALID_BLOCKER_SEVERITIES); delta_envelope P3 blockers are enforced in decisions.py and extract_p2_round_findings.
    norm_bsevs = tuple(s for s in cm_config.VALID_BLOCKER_SEVERITIES if s in cm_config.effective_blocker_severities_from_config(parsed, include_path_escalations=False))
    docs_only_sevs = cm_config.configured_docs_only_severities(parsed, blocking_severities=norm_bsevs)
    if docs_only_sevs is not None and pub != "cloud_app":
        raise ValueError("docs_only_severities requires gate.publisher: cloud_app")
    resolved_prof = policy_profiles.resolve_policy_profile(audit["policy_profile"]).name if (isinstance(audit, Mapping) and audit.get("policy_profile") is not None) else None
    pol_prof = resolved_prof if (resolved_prof == "solo" or norm_bsevs != cm_config.VALID_BLOCKER_SEVERITIES) else None
    return RepoPolicy(None if "P2" not in bsevs else p2_cfg.p2_round_limit, p2_cfg.p2_limit_require_owner, p2_cfg.protected_paths, tuple(dict.fromkeys(a.strip().lower() for a in auth if a.strip())), tuple(dict.fromkeys(o.strip().lower() for o in owners if o.strip())), pub, isinstance(parsed.get("gate"), Mapping) and "publisher" in parsed["gate"], True, None, pr_ops_cfg, auto_approve, auto_merge=auto_merge, blocker_severities=norm_bsevs, docs_only_severities=docs_only_sevs, policy_profile=pol_prof, p2_followup_issue=p2_cfg.p2_followup_issue, **limits)
def _read_strict_json_map(raw: str, fp: str) -> dict[str, Any]:
    if not raw:
        try:
            raw = Path(fp).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"failed to read config file: {exc}") from exc
    if not isinstance(pl := _strict_json_obj(raw), Mapping) or any(not str(k).strip() for k in pl) or len(norm := {str(k).strip().lower(): v for k, v in pl.items()}) != len(pl):
        raise ValueError("config must be a JSON object with unique non-empty repo keys")
    return norm
_POLICY_PROJECTION_KEYS = frozenset({
    *_PR_SIZE_KEYS,
    "p2_round_limit",
    "p2_limit_require_owner",
    "p2_followup_issue",
    "protected_paths",
    "decision_authorities",
    "owner_logins",
    "gate_publisher",
    "pr_ops_config", "auto_approve", "auto_merge", "blocker_severities", "docs_only_severities", "policy_profile",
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
        if docs_only_severities is not None and gate_publisher != "cloud_app":
            raise ValueError("docs_only_severities requires gate_publisher: cloud_app")
        policy_profile = policy_profiles.resolve_policy_profile(data["policy_profile"]).name if data.get("policy_profile") is not None else None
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
        docs_only_severities=docs_only_severities,
        policy_profile=policy_profile,
        p2_followup_issue=p2_followup_issue,
        **limits,
    )


def export_repo_policy_projection(config_text: str) -> dict[str, Any]:
    """Export a minimal zero-content-read JSON policy projection from ``code-mower.yml`` text."""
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
    if policy.docs_only_severities is not None and policy.gate_publisher == "cloud_app": projection["docs_only_severities"] = list(policy.docs_only_severities)  # noqa: E701
    if policy.policy_profile is not None and (policy.policy_profile == "solo" or policy.blocker_severities != cm_config.VALID_BLOCKER_SEVERITIES): projection["policy_profile"] = policy.policy_profile  # noqa: E701
    if policy.p2_followup_issue is not None: projection["p2_followup_issue"] = policy.p2_followup_issue  # noqa: E701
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
def _env_created_at_ok(marker: Mapping[str, Any], body: str, latest_base_change_at: str) -> bool:
    if not isinstance(tok := (marker["delta_envelope"] if "delta_envelope" in marker else (em[0] if len(em := audit_publication.DELTA_ENVELOPE_MARKER_RE.findall(body or "")) == 1 else None)), str):
        return True
    try:
        return len(p := tok.split(".", 1)) == 2 and hashlib.sha256(raw := base64.urlsafe_b64decode(p[0] + "=" * (-len(p[0]) % 4))).hexdigest() == p[1] and isinstance(pl := _strict_json_obj(raw.decode("utf-8")), Mapping) and _after_base_change({"created_at": str(pl.get("created_at") or "")}, latest_base_change_at)
    except (ValueError, UnicodeError):
        return False
def is_blocked_publication_waived(comment: Mapping[str, Any], marker: Mapping[str, Any], *, lane: str, decision_records: Sequence[cm_decisions.DecisionRecord], latest_base_change_at: str = "", blocker_severities: Sequence[str] | frozenset[str] = cm_config.VALID_BLOCKER_SEVERITIES, base_blocker_severities: Sequence[str] | frozenset[str] | None = None, head_sha: str = "") -> bool:
    if not (decision_records and _after_base_change(comment, latest_base_change_at) and _after_base_change({"created_at": utc_iso_from_epoch(marker.get("created_at"))}, latest_base_change_at) and _env_created_at_ok(marker, body := str(comment.get("body") or ""), latest_base_change_at)):
        return False
    blk_sevs = frozenset(blocker_severities)
    if base_blocker_severities is not None and cm_config.MANDATORY_BLOCKER_SEVERITIES.issubset(blk_sevs) and blk_sevs < (base_sevs := frozenset(base_blocker_severities)):
        rem = _parse_blocked_publication_findings(comment, marker, lane=lane, latest_base_change_at=latest_base_change_at, base_sevs=base_sevs, eff_sevs=blk_sevs, head_sha=head_sha)
        return bool(rem) and all(cm_decisions.decision_for_finding(f, decision_records) is not None for f in rem)
    if "delta_envelope" in marker or blk_sevs == frozenset(cm_config.VALID_BLOCKER_SEVERITIES):
        return cm_decisions.audit_blockers_are_decision_covered(body, decision_records, lane=lane)
    f_m, p_m = list(cm_decisions.AUDIT_FINDINGS_MARKER_RE.finditer(body)), list(cm_decisions.AUDIT_PUBLICATION_MARKER_RE.finditer(body))
    if len(f_m) + len(p_m) != 1: return False  # noqa: E701
    if not p_m:
        blockers = [f for f in cm_decisions.extract_audit_findings(body, lane=lane) if f.severity in blk_sevs]
        return bool(blockers) and all(cm_decisions.decision_for_finding(f, decision_records) is not None for f in blockers)
    pl, exp_ln = cm_decisions._decode_json_object_no_dupes(p_m[0].group(1)), cm_decisions._normalized_lane(lane)
    if pl is None: return False  # noqa: E701
    if "delta_envelope" in pl: return cm_decisions.audit_blockers_are_decision_covered(body, decision_records, lane=lane)  # noqa: E701
    if pl.get("schema") != cm_decisions.AUDIT_PUBLICATION_SCHEMA or pl.get("verdict") != "BLOCKED" or not (p_ln := cm_decisions._normalized_lane(str(pl.get("lane") or ""))) or (exp_ln and p_ln != exp_ln) or not isinstance(raw_f := pl.get("findings"), list) or pl.get("findings_truncated") is not False or ("findings_total" in pl and (isinstance(pl["findings_total"], bool) or not isinstance(pl["findings_total"], int) or pl["findings_total"] != len(raw_f))) or ((p_sha := str(pl.get("head_sha_start") or "").strip().lower()) and (p_end := str(pl.get("head_sha_end") or "").strip().lower()) and p_end != p_sha): return False  # noqa: E701
    blockers, seen = [], set()
    for raw in raw_f:
        if not isinstance(raw, Mapping): return False  # noqa: E701
        sev, title, fpath, fid, line = cm_decisions._compact(raw.get("severity")).upper(), cm_decisions._compact(raw.get("title"), 1_000), cm_decisions._compact(raw.get("file"), 1_000), cm_decisions._compact(raw.get("finding_id"), 1_000), raw.get("line")
        is_blk = sev in blk_sevs
        if sev not in {"P0", "P1", "P2", "P3"} or not title or not fpath or not fid or fid in seen or (line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 0)) or (not (cm_decisions.AUDIT_PUBLICATION_STABLE_ID_RE.fullmatch(fid) is not None and fid.split(":", 1)[0] == p_ln) and (is_blk or cm_decisions.AUDIT_PUBLICATION_DISPLAY_ID_RE.fullmatch(fid) is None)): return False  # noqa: E701
        seen.add(fid)
        if is_blk: blockers.append(cm_decisions.AuditFinding(severity=sev, title=title, location=f"{fpath}:{line}" if isinstance(line, int) and line >= 1 else fpath, detail="", lane=p_ln, finding_id=fid, title_is_sanitized=True, blocking=True, head_sha=p_sha if _FULL_SHA_RE.fullmatch(p_sha) else ""))  # noqa: E701
    return bool(blockers) and all(cm_decisions.decision_for_finding(f, decision_records) is not None for f in blockers)
def utc_iso_from_epoch(epoch: Any, fallback: str = "") -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z") if type(epoch) is int and epoch > 0 else str(fallback or "")
def _order_shas_to_head(items: Iterable[tuple[str, Any]], target_sha: str) -> list[str]:
    first: dict[str, Any] = {}
    [first.__setitem__(sha, key) for sha, key in items if sha not in first or key < first[sha]]
    return ordered[: ordered.index(target_sha) + 1] if target_sha in (ordered := [sha for sha, _ in sorted(first.items(), key=lambda kv: kv[1])]) else []
def required_p2_lanes(labels: Iterable[str], *, blocked_head_lanes: Iterable[str], norm_builder: Callable[[str], str], norm_product: Callable[[str], str], recognized_builders: frozenset[str]) -> tuple[frozenset[str], set[str]] | None:
    label_set = set(labels)
    if not (b_norms := [norm_builder(lbl.split(":", 1)[1].strip()) for lbl in label_set if lbl.lower().startswith("builder:")]) or any(n not in recognized_builders for n in b_norms):
        return None
    b_lanes, needed, blk_head, blk_lbls = set(b_norms) - {"human"}, {norm_product(lbl[6:].removesuffix("-audit").removesuffix("-review")) for lbl in label_set if lbl.startswith("needs-") and lbl.endswith(("-audit", "-review"))} - {""}, {ln for ln in blocked_head_lanes if ln}, {norm_product(lbl.removesuffix("-audit-blocked").removesuffix("-review-blocked")) for lbl in label_set if lbl.endswith(("-audit-blocked", "-review-blocked"))} - {""}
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
            owner_allowed = author.lower() in owners and (solo_self or author.lower() != pr_auth)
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
def extract_p2_round_findings(marker: Mapping[str, Any], *, body: str = "") -> tuple[int, int, int, tuple[str, ...], tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
    verdict = str(marker.get("verdict") or "").strip().upper()
    if len(em := audit_publication.DELTA_ENVELOPE_MARKER_RE.findall(body or "")) > 1 or ("delta_envelope" in marker and em and em[0] != marker["delta_envelope"]) or (env := cm_decisions._delta_envelope_info(env_tok, lane=str(marker.get("lane") or "").strip().lower().replace("_", "-"), verdict=verdict, head_sha=str(marker.get("head_sha_start") or "").strip().lower()) if (env_tok := marker["delta_envelope"] if "delta_envelope" in marker else (em[0] if em else None)) is not None else (frozenset(), frozenset())) is None:
        return _FAIL_CLOSED_FINDINGS
    if verdict == "PASS" and "findings" not in marker and marker.get("findings_truncated") is not True:
        return _FAIL_CLOSED_FINDINGS if env[0] else (0, 0, 0, (), (), ())
    if not (isinstance(raw_f := marker.get("findings"), list) and marker.get("findings_truncated") is not True and not (type(raw_t := marker.get("findings_total")) is int and raw_t > len(raw_f)) and all(isinstance(i, Mapping) for i in raw_f)) or not env[0].issubset({str(i.get("finding_id") or "").strip() for i in raw_f}) or any((sev := str(i.get("severity") or "").strip().upper()) not in {"P0", "P1", "P2"} and (sev in env[1] or str(i.get("finding_id") or "").strip() in env[0]) for i in raw_f):
        return _FAIL_CLOSED_FINDINGS
    p0, p1, p2i = sum(str(i.get("severity") or "").strip().upper() == "P0" for i in raw_f), sum(str(i.get("severity") or "").strip().upper() == "P1" for i in raw_f), [i for i in raw_f if str(i.get("severity") or "").strip().upper() == "P2"]
    return _FAIL_CLOSED_FINDINGS if verdict == "BLOCKED" and (p0, p1, len(p2i)) == (0, 0, 0) else (p0, p1, len(p2i), tuple(fid for i in p2i if (fid := str(i.get("finding_id") or "").strip())), tuple((fid, fp) for i in p2i if (fid := str(i.get("finding_id") or "").strip()) and (fp := str(i.get("file") or "").strip())), tuple((fid, ft) for i in p2i if (fid := str(i.get("finding_id") or "").strip()) and (ft := str(i.get("title") or "").strip())))
def evaluate_p2_history(entries: Sequence[P2RoundEntry], *, current_head_sha: str, repo_policy: RepoPolicy, required_lanes: frozenset[str], current_ci_passed: bool, round_diffs: Mapping[tuple[str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]]], round_ci_passed: Mapping[str, bool]) -> p2_cap.P2CapEvaluation | None:
    if repo_policy.p2_round_limit is None or not required_lanes or not current_ci_passed or not _FULL_SHA_RE.fullmatch(target := str(current_head_sha or "").strip().lower()) or len(ordered := _order_shas_to_head(((e.head_sha, (pts, e.comment_id, e.order_index)) for e in entries if e.lane in required_lanes and (pts := p2_cap._parse_timestamp(e.timestamp))[0] == 1), target)) < repo_policy.p2_round_limit:
        return None
    diffs, reset_idx = {ordered[0]: ((), ())}, 0
    for idx in range(1, len(ordered)):
        reset_idx, diffs[ordered[idx]] = (idx, ((), ())) if (pair := round_diffs.get((ordered[idx - 1], ordered[idx]))) is None else (reset_idx, pair)
    return None if (len(verified := set(ordered[reset_idx:])) < repo_policy.p2_round_limit or target not in verified) else _safe_api(p2_cap.evaluate_p2_cap, [p2_cap.AuditRoundRecord(e.head_sha, e.lane, e.p0, e.p1, e.p2, current_ci_passed if e.head_sha == target else bool(round_ci_passed.get(e.head_sha, False)), e.finding_ids, e.timestamp, e.finding_files, *diffs.get(e.head_sha, ((), ())), e.finding_titles) for e in entries if e.head_sha in verified and e.lane in required_lanes], current_head_sha=target, p2_round_limit=repo_policy.p2_round_limit, require_owner=repo_policy.p2_limit_require_owner, required_lanes=required_lanes, current_ci_passed=current_ci_passed)
def find_winning_p2_graduation_marker(evaluation: p2_cap.P2CapEvaluation, *, comments: Sequence[Mapping[str, Any]], pr_number: int, head_sha: str, trusted_authors: Iterable[str], base_ref: str = "", base_sha: str = "", latest_base_change_at: str = "") -> tuple[int | None, int | str] | None:
    trusted, target, need = {a for raw in trusted_authors if (a := str(raw).strip().lower()) and a not in _FORBIDDEN_GRAD_AUTHORS}, head_sha.lower(), set(evaluation.remaining_finding_ids)
    for c in reversed(comments):
        if isinstance(c, Mapping) and str(((c.get("user") or {}).get("login")) or "").strip().lower() in trusted and _after_base_change(c, latest_base_change_at) and p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX in (body := str(c.get("body") or "")) and (pl := _strict_json_obj(body.split(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX, 1)[1].split(" -->", 1)[0])) and str(pl.get("head_sha") or "").lower() == target and ("base_ref" not in pl or str(pl.get("base_ref") or "").strip() == base_ref) and ("base_sha" not in pl or _exact_sha(pl.get("base_sha"), base_sha.lower())) and type(pl.get("counted_rounds")) is int and pl["counted_rounds"] == evaluation.counted_rounds and type(pl.get("limit")) is int and pl["limit"] == evaluation.limit and ("pr_number" not in pl or (type(pl["pr_number"]) is int and pl["pr_number"] == pr_number)) and isinstance(fids := pl.get("remaining_finding_ids"), list) and need.issubset(str(x) for x in fids) and ((type(ref := pl.get("followup_issue")) is int and ref > 0) or (isinstance(ref, str) and p2_cap._SAFE_ISSUE_REF_RE.fullmatch(ref.strip()))):
            return (c.get("id") if type(c.get("id")) is int and c["id"] >= 1 else None), (ref if type(ref) is int else ref.strip())
    return None
def resolve_p2_cap_verdict(evaluation: p2_cap.P2CapEvaluation | None, *, comments: Sequence[Mapping[str, Any]], pr_number: int, head_sha: str, protected_hits: Sequence[str], independent_passed: Sequence[str], trusted_authors: Iterable[str], base_ref: str = "", base_sha: str = "", latest_base_change_at: str = "") -> tuple[str, str, tuple[str, ...]] | None:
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
def _check_historical_ci_passed(client: Any, slug: str, sha: str, *, pr_number: int, base_branch: str, is_internal_check: Callable[..., bool], housekeeping_re: re.Pattern[str], passing_conclusions: frozenset[str], verify_hk: Callable[[Mapping[str, Any], str, frozenset[str] | None], tuple[str | None, bool, bool]] | None, touched_paths: frozenset[str] | None, check_runs: Sequence[Mapping[str, Any]] | None = None, is_trusted_audit_status: Callable[[Mapping[str, Any]], bool] | None = None) -> bool:
    runs = check_runs if check_runs is not None else _safe_api(client.list_check_runs, slug, sha)
    if runs is None or (statuses := _safe_api(client.list_commit_statuses, slug, sha)) is None:
        return False
    passing, seen_ctx = False, set()
    for run in runs:
        name, app_slug = str(run.get("name") or "").strip(), (str(run["app"].get("slug") or "") if isinstance(run.get("app"), Mapping) else None)
        if not ((rsha := str(run.get("head_sha") or "").strip().lower()) and rsha != sha):
            is_ga = str(app_slug or "").strip().lower() == "github-actions"
            is_ga_hk = is_ga and housekeeping_re.fullmatch(name.lower()) is not None
            wf_path, is_hk_pass, is_non_hk = verify_hk(run, sha, touched_paths) if (verify_hk and (is_ga_hk or (is_ga and run.get("details_url")))) else (None, False, False)
            if not is_internal_check(name, app_slug=app_slug, is_check_run=True, verified_workflow_path=wf_path):
                if str(run.get("status") or "").lower() != "completed" or (conc := str(run.get("conclusion") or "").lower()) not in passing_conclusions:
                    return False
                passing = passing or (conc == "success" and (is_non_hk if (is_ga and verify_hk) else _prs_match(run.get("pull_requests"), pr_number, base_branch, require_present=True)) and _prs_match(run.get("pull_requests"), pr_number, base_branch) and not (is_hk_pass or (is_ga_hk and not is_non_hk)))
    for st in statuses:
        if (ctx := str(st.get("context") or "").strip()) and ctx not in seen_ctx and (not is_internal_check(ctx, is_check_run=False) or (is_trusted_audit_status is not None and ctx.startswith(_AUDIT_CHECK_PREFIX) and is_trusted_audit_status(st))) and (seen_ctx.add(ctx) or str(st.get("state") or "").lower()) != "success":
            return False
    return passing
def collect_p2_history_evidence(client: Any, slug: str, *, repo_id: int | None, pr_number: int, head_sha: str, default_branch: str, base_branch: str, repo_private: bool | None, labels: Sequence[str], comments: Sequence[Mapping[str, Any]], publication_runs: dict[int, Mapping[str, Any]], repo_policy: RepoPolicy | None, parse_binding: Callable[..., Any], is_internal_check: Callable[..., bool], housekeeping_re: re.Pattern[str], passing_conclusions: frozenset[str], norm_builder: Callable[[str], str], norm_product: Callable[[str], str], recognized_builders: frozenset[str], verify_hk: Callable[[Mapping[str, Any], str, frozenset[str] | None], tuple[str | None, bool, bool]] | None = None, base_touched_paths: frozenset[str] | None = None, diff_provider: Callable[[str, str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None] | None = None, latest_base_change_at: str = "") -> tuple[dict[tuple[str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]]], dict[str, bool]]:
    if repo_policy is None or repo_policy.p2_round_limit is None or not client.actions_read_enabled or repo_id is None or not comments or (repo_private is not False and diff_provider is None):
        return {}, {}
    _ok = lambda body, rid, cid, rsha: isinstance(run := publication_runs.get(rid), Mapping) and run.get("id") == rid and isinstance(rr := run.get("repository"), Mapping) and str(rr.get("full_name") or slug).lower() == slug.lower() and bool(audit_publication.attested(body=body, comment_id=cid, repo=str(rr.get("full_name") or slug), issue_number=pr_number, head_sha=rsha, run=dict(run), repository={"id": repo_id, "full_name": str(rr.get("full_name") or slug), "default_branch": default_branch, **({"private": True} if (repo_private is True or rr.get("private") is True) else ({"private": False} if (repo_private is False or rr.get("private") is False) else {}))}, base_ref=base_branch or None))  # noqa: E731
    raw_cands, latest_head_v = [(str(m.get("head_sha_start") or "").lower(), norm_product(str(m.get("lane") or "")), rid, cid, idx, m, str(c.get("body") or ""), ts) for idx, c in enumerate(comments) if str(((c.get("user") or {}).get("login")) or "").strip().lower() == "github-actions[bot]" and _after_base_change(c, latest_base_change_at) and (p := parse_binding(c, repo_id=repo_id, pr_number=pr_number, head_sha=None)) is not None for m, rid, cid, _ in (p,) if _after_base_change({"created_at": (ts := utc_iso_from_epoch(m.get("created_at"), str(c.get("created_at") or "")))}, latest_base_change_at)], {}
    for rsha, ln, rid, cid, idx, m, body, _ts in raw_cands:
        if rsha == head_sha and ln and (v := str(m.get("verdict") or "").upper()) in {"PASS", "BLOCKED"} and _ok(body, rid, cid, rsha) and (sk := (m.get("created_at") if type(m.get("created_at")) is int else 0, cid, idx)) >= (latest_head_v[ln][0] if ln in latest_head_v else (-1, -1, -1)):
            latest_head_v[ln] = (sk, v)
    if (req_info := required_p2_lanes(labels, blocked_head_lanes={ln for ln, (_sk, v) in latest_head_v.items() if v == "BLOCKED"}, norm_builder=norm_builder, norm_product=norm_product, recognized_builders=recognized_builders)) is None:
        return {}, {}
    cands = [(rsha, ln, rid, cid, idx, pts, m, body) for rsha, ln, rid, cid, idx, m, body, ts in raw_cands if ln in req_info[0] and (pts := p2_cap._parse_timestamp(ts))[0] == 1]
    if not any(rsha == head_sha and str(m.get("verdict") or "").upper() == "BLOCKED" and _ok(body, rid, cid, rsha) and (f := extract_p2_round_findings(m, body=body))[:2] == (0, 0) and f[2] > 0 for rsha, _ln, rid, cid, _, _, m, body in cands) or len({c[0] for c in cands}) < repo_policy.p2_round_limit:
        return {}, {}
    by_slot: dict[tuple[str, str], list[int]] = {}
    [by_slot.setdefault((rsha, ln), []).append(rid) for rsha, ln, rid, *_ in sorted(cands, key=lambda x: (x[5], x[3], x[4]), reverse=True)]
    tried, cap = set(), min(48, max(24, repo_policy.p2_round_limit * 4))
    [publication_runs.__setitem__(rid, run_obj) for rank in range(max((len(v) for v in by_slot.values()), default=0)) for rids in by_slot.values() if rank < len(rids) and (rid := rids[rank]) not in publication_runs and rid not in tried and len(tried) < cap and (tried.add(rid) or (run_obj := _safe_api(client.get_publication_workflow_run, slug, rid)) is not None)]
    if len(ordered := _order_shas_to_head(((rsha, (pts, cid, idx)) for rsha, _ln, rid, cid, idx, pts, _m, body in cands if _ok(body, rid, cid, rsha)), head_sha)) < repo_policy.p2_round_limit:
        return {}, {}
    diffs, reset_idx = {}, 0
    for idx in range(1, len(ordered)):
        cmp_res = (_norm_diff_pair(_safe_api(diff_provider, slug, ordered[idx - 1], ordered[idx])) if diff_provider is not None else None) or (_safe_api(client.compare_commits_metadata, slug, ordered[idx - 1], ordered[idx], repo_private=repo_private) if repo_private is False else None)
        reset_idx = idx if cmp_res is None else (diffs.__setitem__((ordered[idx - 1], ordered[idx]), cmp_res) or reset_idx)
    return (diffs, {}) if len(verified := ordered[reset_idx:]) < repo_policy.p2_round_limit else (diffs, {sha: _check_historical_ci_passed(client, slug, sha, pr_number=pr_number, base_branch=base_branch, is_internal_check=is_internal_check, housekeeping_re=housekeeping_re, passing_conclusions=passing_conclusions, verify_hk=verify_hk, touched_paths=None if base_touched_paths is None else (base_touched_paths | frozenset(p.lower() for cf, rf in diffs.values() for p in (*cf, *(x for pair in rf for x in pair))))) for sha in verified if sha != head_sha})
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
def is_blocked_check_run_waived(run: Mapping[str, Any], *, lane: str, pr_number: int, head_sha: str, decision_records: Sequence[cm_decisions.DecisionRecord], norm_lane: Callable[[str], str], latest_base_change_at: str = "", blocker_severities: Sequence[str] | frozenset[str] = cm_config.VALID_BLOCKER_SEVERITIES, base_blocker_severities: Sequence[str] | frozenset[str] | None = None) -> bool:
    blk_sevs, target = frozenset(blocker_severities), str(head_sha or "").strip().lower()
    base_sevs = frozenset(base_blocker_severities) if base_blocker_severities is not None else blk_sevs
    narrowed = base_blocker_severities is not None and cm_config.MANDATORY_BLOCKER_SEVERITIES.issubset(blk_sevs) and blk_sevs < base_sevs
    if not decision_records or not _FULL_SHA_RE.fullmatch(target) or not _exact_sha(run.get("head_sha"), target) or not _valid_check_run_ts(run) or not _check_run_after_base_change(run, latest_base_change_at) or (rows := parse_check_run_findings(run, expected_lane=lane, expected_pr_number=pr_number, norm_lane=norm_lane, blocker_severities=base_sevs if narrowed else blk_sevs)) is None: return False  # noqa: E701
    if narrowed and any(r["severity"] not in base_sevs and cm_decisions.AUDIT_PUBLICATION_DISPLAY_ID_RE.fullmatch(r["finding_id"]) is None for r in rows): return False  # noqa: E701
    blockers = [cm_decisions.AuditFinding(severity=r["severity"], title=r["title"], location=f"{r['file']}:{r['line']}" if r["line"] >= 1 else r["file"], detail="", lane=lane, finding_id=r["finding_id"], title_is_sanitized=True, blocking=True, head_sha=target) for r in rows if r["severity"] in blk_sevs]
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

def collect_check_run_p2_history_evidence(client: Any, slug: str, *, pr_number: int, head_sha: str, base_branch: str, repo_private: bool | None, labels: Sequence[str], check_runs: Sequence[Mapping[str, Any]], timeline: Sequence[Mapping[str, Any]], repo_policy: RepoPolicy | None, is_trusted_check_run: Callable[[Mapping[str, Any]], bool], is_internal_check: Callable[..., bool], housekeeping_re: re.Pattern[str], passing_conclusions: frozenset[str], norm_builder: Callable[[str], str], norm_product: Callable[[str], str], recognized_builders: frozenset[str], verify_hk: Callable[[Mapping[str, Any], str, frozenset[str] | None], tuple[str | None, bool, bool]] | None = None, base_touched_paths: frozenset[str] | None = None, diff_provider: Callable[[str, str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None] | None = None, latest_base_change_at: str = "", comments: Sequence[Mapping[str, Any]] = (), publication_runs: dict[int, Mapping[str, Any]] | None = None, repo_id: int | None = None, default_branch: str = "", parse_binding: Callable[..., Any] | None = None, is_trusted_audit_status: Callable[[Mapping[str, Any]], bool] | None = None, current_ci_passed: bool | None = None) -> tuple[dict[tuple[str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]]], dict[str, bool], tuple[Mapping[str, Any], ...]]:
    if repo_policy is None or repo_policy.p2_round_limit is None or repo_policy.p2_round_limit > 48 or (repo_private is not False and diff_provider is None) or current_ci_passed is False: return {}, {}, ()  # noqa: E701
    if current_ci_passed is None:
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
    can_read_pub = bool(comments and publication_runs is not None and parse_binding is not None and repo_id is not None and getattr(client, "actions_read_enabled", False))
    _ok = (lambda body, rid, cid, rsha: isinstance(run := publication_runs.get(rid), Mapping) and run.get("id") == rid and isinstance(rr := run.get("repository"), Mapping) and str(rr.get("full_name") or slug).lower() == slug.lower() and bool(audit_publication.attested(body=body, comment_id=cid, repo=str(rr.get("full_name") or slug), issue_number=pr_number, head_sha=rsha, run=dict(run), repository={"id": repo_id, "full_name": str(rr.get("full_name") or slug), "default_branch": default_branch, **({"private": True} if (repo_private is True or rr.get("private") is True) else ({"private": False} if (repo_private is False or rr.get("private") is False) else {}))}, base_ref=base_branch or None))) if can_read_pub and publication_runs is not None else None  # noqa: E731
    if can_read_pub and _ok is not None and parse_binding is not None:
        latest_c_head: dict[str, tuple[tuple[int, int, int], str, Mapping[str, Any], str]] = {}
        for idx, c in enumerate(comments):
            if str(((c.get("user") or {}).get("login")) or "").strip().lower() == "github-actions[bot]" and _after_base_change(c, latest_base_change_at) and (p := parse_binding(c, repo_id=repo_id, pr_number=pr_number, head_sha=target)) is not None:
                m, rid, cid, _ = p
                if (ln := norm_product(str(m.get("lane") or ""))) and (v := str(m.get("verdict") or "").upper()) in {"PASS", "BLOCKED"} and _after_base_change({"created_at": (ts := utc_iso_from_epoch(m.get("created_at"), str(c.get("created_at") or "")))}, latest_base_change_at) and p2_cap._parse_timestamp(ts)[0] == 1 and _ok(body := str(c.get("body") or ""), rid, cid, target):
                    sk = (m.get("created_at") if type(m.get("created_at")) is int else 0, cid, idx)
                    if ln not in latest_c_head or sk >= latest_c_head[ln][0]: latest_c_head[ln] = (sk, v, m, body)  # noqa: E701
        for ln, (_sk, v, m, body) in latest_c_head.items():
            if v == "BLOCKED":
                blocked_lanes.add(ln)
                if (f := extract_p2_round_findings(m, body=body))[:2] == (0, 0) and f[2] > 0: has_p2_head = True  # noqa: E701
    if not has_p2_head or (req_info := required_p2_lanes(labels, blocked_head_lanes=blocked_lanes, norm_builder=norm_builder, norm_product=norm_product, recognized_builders=recognized_builders)) is None:
        return {}, {}, ()
    order_items.extend(it for ln, it in head_order_items if ln in req_info[0])
    cap = min(48, max(24, repo_policy.p2_round_limit * 4))
    if not (full_tl := _timeline_head_shas(timeline, head_sha=target, latest_base_change_at=latest_base_change_at)): return {}, {}, ()  # noqa: E701
    cand_shas, c_ts, bad_shas, bad_ts, runs_by_sha = full_tl[-cap:], {}, set(), {}, {}
    if can_read_pub and _ok is not None and publication_runs is not None and parse_binding is not None:
        c_cands, tried = [(str(m.get("head_sha_start") or "").lower(), rid, cid, idx, pts, str(c.get("body") or "")) for idx, c in enumerate(comments) if str(((c.get("user") or {}).get("login")) or "").strip().lower() == "github-actions[bot]" and _after_base_change(c, latest_base_change_at) and (p := parse_binding(c, repo_id=repo_id, pr_number=pr_number, head_sha=None)) is not None for m, rid, cid, _ in (p,) if norm_product(str(m.get("lane") or "")) in req_info[0] and _after_base_change({"created_at": (ts := utc_iso_from_epoch(m.get("created_at"), str(c.get("created_at") or "")))}, latest_base_change_at) and (pts := p2_cap._parse_timestamp(ts))[0] == 1], set()
        for rsha, rid, cid, idx, pts, body in sorted(c_cands, key=lambda x: (x[4], x[2], x[3]), reverse=True):
            if rid not in publication_runs and rid not in tried and len(tried) < cap:
                tried.add(rid)
                if (run_obj := _safe_api(client.get_publication_workflow_run, slug, rid)) is not None:
                    publication_runs[rid] = run_obj
            if rid not in publication_runs:
                bad_shas.add(rsha)
                bad_ts[rsha] = max(bad_ts[rsha], pts) if rsha in bad_ts else pts
            elif _ok(body, rid, cid, rsha):
                order_items.append((rsha, (pts, cid, idx)))
                c_ts[rsha] = min(c_ts[rsha], pts) if rsha in c_ts else pts
    tl_hist = [s for s in cand_shas if s != target]
    extra_c = [] if len(full_tl) > cap else sorted((s for s in c_ts if s != target and s not in cand_shas), key=lambda s: c_ts[s])
    all_hist_shas = [*extra_c, *tl_hist][-cap:]
    hist_scope = set(all_hist_shas) | {target}
    if len(hist_scope) < repo_policy.p2_round_limit: return {}, {}, ()  # noqa: E701
    for s, pts in c_ts.items():
        if s not in hist_scope: bad_shas.add(s); bad_ts[s] = max(bad_ts[s], pts) if s in bad_ts else pts  # noqa: E701, E702
    order_items, hist_audit_shas = [it for it in order_items if it[0] in hist_scope], {s for s in c_ts if s in hist_scope and s != target}
    for rsha in all_hist_shas:
        if rsha == target: continue  # noqa: E701
        exp_runs, exp_ok = (None, False) if (runs := _safe_api(client.list_check_runs, slug, rsha)) is None else _expand_cross_pr_audit_check_runs(client, slug, rsha, runs, pr_number=pr_number, is_trusted_check_run=is_trusted_check_run, norm_lane=norm_product)
        if not exp_ok or exp_runs is None:
            bad_shas.add(rsha)
            if rsha in c_ts: bad_ts[rsha] = max(bad_ts[rsha], c_ts[rsha]) if rsha in bad_ts else c_ts[rsha]  # noqa: E701
            continue
        runs_by_sha[rsha] = exp_runs
        for (_s, lane), ((_st, rid, idx), run) in _latest_trusted_check_runs(runs_by_sha[rsha], target_sha=rsha, is_trusted_check_run=is_trusted_check_run, norm_lane=norm_product, expected_pr_number=pr_number).items():
            if lane not in req_info[0]: continue  # noqa: E701
            after_bc, pts = _check_run_after_base_change(run, latest_base_change_at), p2_cap._parse_timestamp(_check_run_timestamp(run))
            if not after_bc:
                if rsha in c_ts: bad_shas.add(rsha); bad_ts[rsha] = max(bad_ts[rsha], c_ts[rsha]) if rsha in bad_ts else c_ts[rsha]  # noqa: E701, E702
                continue
            hist_audit_shas.add(rsha)
            is_pass = _check_run_header_matches(run, expected_lane=lane, expected_pr_number=pr_number, expected_verdict="pass", norm_lane=norm_product)[0]
            is_parsed_blk = not is_pass and parse_check_run_findings(run, expected_lane=lane, expected_pr_number=pr_number, norm_lane=norm_product) is not None
            hist_runs.append(run if str(run.get("head_sha") or "").strip().lower() == rsha else {**run, "head_sha": rsha})
            if pts[0] == 1 and (is_pass or is_parsed_blk): order_items.append((rsha, (pts, rid, idx)))  # noqa: E701
            else:
                bad_shas.add(rsha)
                if pts[0] == 1: bad_ts[rsha] = max(bad_ts[rsha], pts) if rsha in bad_ts else pts  # noqa: E701
                elif rsha in c_ts: bad_ts[rsha] = max(bad_ts[rsha], c_ts[rsha]) if rsha in bad_ts else c_ts[rsha]  # noqa: E701
    if len(ordered := _order_shas_to_head(order_items, target)) < repo_policy.p2_round_limit: return {}, {}, tuple(hist_runs)  # noqa: E701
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
    if len(verified := ordered[reset_idx:]) < repo_policy.p2_round_limit:
        return diffs, {}, tuple(hist_runs)
    verified_set, touched = set(verified), None if base_touched_paths is None else (base_touched_paths | frozenset(p.lower() for cf, rf in diffs.values() for p in (*cf, *(x for pair in rf for x in pair))))
    ci_map = {sha: (sha in runs_by_sha and _check_historical_ci_passed(client, slug, sha, pr_number=pr_number, base_branch=base_branch, is_internal_check=is_internal_check, housekeeping_re=housekeeping_re, passing_conclusions=passing_conclusions, verify_hk=verify_hk, touched_paths=touched, check_runs=runs_by_sha[sha], is_trusted_audit_status=is_trusted_audit_status)) for sha in verified if sha != target}
    return diffs, ci_map, tuple(r for r in hist_runs if (s := str(r.get("head_sha") or "").strip().lower()) in verified_set or s in bad_shas)

def _is_safe_repo_path(path: str) -> bool:
    return isinstance(path, str) and bool(path) and path == path.strip() and "\\" not in path and not any(ord(c) < 32 or ord(c) == 127 for c in path) and not any(p in {"", ".", ".."} for p in path.split("/"))


def is_docs_only_path(path: str) -> bool:
    """Fail-closed docs-only path allowlist (matching `scripts/classify_ci_scope.py` paths; metadata-only PR files API carries no git mode)."""
    if not _is_safe_repo_path(path):
        return False
    parts = path.split("/")
    if any(p.startswith(".") for p in parts):
        return False
    if len(parts) == 1:
        return path in _ROOT_EXACT_DOCS or (path.endswith(".md") and len(path) > 3)
    return parts[0] == "docs" and (path == "docs/docs-manifest.yml" or (parts[-1].endswith(".md") and len(parts[-1]) > 3))


def is_strictly_docs_only_pr(changed_paths: Sequence[str] | None, *, protected_paths: Sequence[str] = cm_config.DEFAULT_PROTECTED_PATHS) -> bool:
    """Return True iff `changed_paths` is non-empty, unique, strictly docs-only, and hits zero protected/regulated paths."""
    if not changed_paths or isinstance(changed_paths, (str, bytes, bytearray)):
        return False
    paths = tuple(changed_paths)
    if not all(is_docs_only_path(p) for p in paths) or len({p.casefold() for p in paths}) != len(paths):
        return False
    all_protected = tuple(dict.fromkeys((*cm_config.DEFAULT_PROTECTED_PATHS, *protected_paths)))
    try:
        if cm_config.matched_protected_paths(paths, all_protected):
            return False
        crit = policy_profiles.resolve_live_audit_profile("solo", None, paths)
    except (ValueError, TypeError):
        return False
    return crit is None or crit.profile.name != "regulated"


def _snapshot_docs_only_paths(snapshot: Any) -> tuple[str, ...] | None:
    # Cloud Gate is strictly zero-content-read (ADR #1146): GitHub's /pulls/{n}/files
    # metadata API omits git file modes, so reject mode-only/binary changes (0 line
    # changes) and any explicit non-100644 mode metadata; full git-tree mode checks
    # remain enforced by CI (`classify_ci_scope.py`) and P0/P1 audits (always blocking).
    raw_files = getattr(snapshot, "changed_files", None)
    if raw_files is None or not raw_files or getattr(snapshot, "changed_files_incomplete", False) or getattr(snapshot, "changed_files_count", None) not in (None, len(raw_files)) or getattr(snapshot, "pr_changed_files", None) not in (None, len(raw_files)):
        return None
    paths: list[str] = []
    for raw in raw_files:
        mode = old_mode = new_mode = None
        has_pos_lines = False
        if isinstance(raw, Mapping):
            fn, st, prev = raw.get("filename"), raw.get("status"), raw.get("previous_filename")
            mode, old_mode, new_mode = raw.get("mode"), raw.get("old_mode"), raw.get("new_mode")
            add, dele, chg = raw.get("additions"), raw.get("deletions"), raw.get("changes")
            has_pos_lines = type(add) is int and type(dele) is int and add >= 0 and dele >= 0 and (add + dele) > 0 and (chg is None or (type(chg) is int and chg == add + dele))
        elif hasattr(raw, "filename") and hasattr(raw, "status"):
            fn, st, prev = raw.filename, raw.status, getattr(raw, "previous_filename", None)
            mode, old_mode, new_mode = getattr(raw, "mode", None), getattr(raw, "old_mode", None), getattr(raw, "new_mode", None)
            add, dele = getattr(raw, "additions", None), getattr(raw, "deletions", None)
            has_pos_lines = bool(getattr(raw, "has_line_counts", False)) and type(add) is int and type(dele) is int and add >= 0 and dele >= 0 and (add + dele) > 0
        elif isinstance(raw, tuple) and len(raw) >= 4:
            fn, st, prev = raw[0], raw[1], (raw[4] if len(raw) > 4 else None)
            has_pos_lines = type(raw[2]) is int and type(raw[3]) is int and raw[2] >= 0 and raw[3] >= 0 and (raw[2] + raw[3]) > 0
        else:
            return None
        norm_st = st.strip().lower() if type(st) is str else ""
        if (
            type(fn) is not str or norm_st not in _DOCS_ONLY_ALLOWED_STATUSES or prev is not None or not has_pos_lines
            or (mode is not None and mode != "100644")
            or (new_mode is not None and new_mode != "100644")
            or (old_mode is not None and old_mode != ("000000" if norm_st == "added" else "100644"))
        ):
            return None
        paths.append(fn)
    return tuple(paths) if len({p.casefold() for p in paths}) == len(paths) else None


def is_blocked_check_run_advisory_only(
    run: Mapping[str, Any], *, lane: str, pr_number: int, head_sha: str, norm_lane: Callable[[str], str],
    latest_base_change_at: str = "",
    base_blocker_severities: Sequence[str] | frozenset[str] = cm_config.VALID_BLOCKER_SEVERITIES,
    effective_blocker_severities: Sequence[str] | frozenset[str] = cm_config.VALID_BLOCKER_SEVERITIES,
) -> bool:
    """Return True iff a complete, non-truncated exact-HEAD blocked Check Run has zero findings in `effective_blocker_severities`."""
    base_sevs, eff_sevs = frozenset(base_blocker_severities), frozenset(effective_blocker_severities)
    target = str(head_sha or "").strip().lower()
    if not _FULL_SHA_RE.fullmatch(target) or not _exact_sha(run.get("head_sha"), target):
        return False
    if not cm_config.MANDATORY_BLOCKER_SEVERITIES.issubset(eff_sevs) or eff_sevs >= base_sevs:
        return False
    if not _valid_check_run_ts(run) or not _check_run_after_base_change(run, latest_base_change_at):
        return False
    rows = parse_check_run_findings(run, expected_lane=lane, expected_pr_number=pr_number, norm_lane=norm_lane, blocker_severities=base_sevs)
    demoted = base_sevs - eff_sevs
    return rows is not None and all(r["severity"] in demoted or (r["severity"] not in eff_sevs and cm_decisions.AUDIT_PUBLICATION_DISPLAY_ID_RE.fullmatch(r["finding_id"]) is not None) for r in rows)


def _parse_blocked_publication_findings(
    comment: Mapping[str, Any], marker: Mapping[str, Any], *, lane: str,
    latest_base_change_at: str, base_sevs: frozenset[str], eff_sevs: frozenset[str], head_sha: str = "",
) -> tuple[cm_decisions.AuditFinding, ...] | None:
    """Strictly parse a complete blocked publication comment and return findings still blocking under `eff_sevs`."""
    body = str(comment.get("body") or "")
    if not (_after_base_change(comment, latest_base_change_at) and _after_base_change({"created_at": utc_iso_from_epoch(marker.get("created_at"))}, latest_base_change_at) and _env_created_at_ok(marker, body, latest_base_change_at)):
        return None
    f_m, p_m = list(cm_decisions.AUDIT_FINDINGS_MARKER_RE.finditer(body)), list(cm_decisions.AUDIT_PUBLICATION_MARKER_RE.finditer(body))
    if f_m or len(p_m) != 1 or audit_publication.COMMENT_TRUNCATED_RE.search(body) or audit_publication.OMITTED_FINDINGS_RE.search(body) or (pl := cm_decisions._decode_json_object_no_dupes(p_m[0].group(1))) is None:
        return None
    exp_ln = cm_decisions._normalized_lane(lane)
    if pl.get("schema") != cm_decisions.AUDIT_PUBLICATION_SCHEMA or pl.get("verdict") != "BLOCKED" or not (p_ln := cm_decisions._normalized_lane(str(pl.get("lane") or ""))) or (exp_ln and p_ln != exp_ln) or not isinstance(raw_f := pl.get("findings"), list) or not raw_f or pl.get("findings_truncated") is not False or ("findings_total" in pl and (isinstance(pl["findings_total"], bool) or not isinstance(pl["findings_total"], int) or pl["findings_total"] != len(raw_f))) or ((p_sha := str(pl.get("head_sha_start") or "").strip().lower()) and (p_end := str(pl.get("head_sha_end") or "").strip().lower()) and p_end != p_sha):
        return None
    if head_sha and (not _FULL_SHA_RE.fullmatch(target := str(head_sha).strip().lower()) or not (_exact_sha(pl.get("head_sha_start"), target) and _exact_sha(pl.get("head_sha_end"), target))):
        return None
    em = audit_publication.DELTA_ENVELOPE_MARKER_RE.findall(body)
    if len(em) > 1 or ("delta_envelope" in pl and em and em[0] != pl["delta_envelope"]):
        return None
    env: tuple[set[str], set[str]] | None = None
    if (env_tok := pl["delta_envelope"] if "delta_envelope" in pl else (em[0] if em else None)) is not None:
        if not _FULL_SHA_RE.fullmatch(p_sha) or (env := cm_decisions._delta_envelope_info(env_tok, lane=p_ln, verdict="BLOCKED", head_sha=p_sha)) is None or not env[0]:
            return None
    demoted, seen, remaining, has_orig_blk = base_sevs - eff_sevs, set(), [], False
    for raw in raw_f:
        if not isinstance(raw, Mapping):
            return None
        sev, title, fpath, fid, line = cm_decisions._compact(raw.get("severity")).upper(), cm_decisions._compact(raw.get("title"), 1_000), cm_decisions._compact(raw.get("file"), 1_000), cm_decisions._compact(raw.get("finding_id"), 1_000), raw.get("line")
        orig_blk = (sev in {"P0", "P1"} or sev in env[1] or fid in env[0]) if env is not None else (sev in base_sevs)
        still_blk = sev in eff_sevs or (((sev in env[1] and sev not in demoted) or (fid in env[0] and sev not in env[1])) if env is not None else (orig_blk and sev not in demoted))
        if sev not in {"P0", "P1", "P2", "P3"} or (env is None and sev not in base_sevs and cm_decisions.AUDIT_PUBLICATION_DISPLAY_ID_RE.fullmatch(fid) is None) or not title or not fpath or not fid or fid in seen or (line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 0)) or (env is not None and (sev in {"P0", "P1"} or sev in env[1]) and fid not in env[0]) or (not (cm_decisions.AUDIT_PUBLICATION_STABLE_ID_RE.fullmatch(fid) is not None and fid.split(":", 1)[0] == p_ln) and ((orig_blk or still_blk) or cm_decisions.AUDIT_PUBLICATION_DISPLAY_ID_RE.fullmatch(fid) is None)):
            return None
        seen.add(fid)
        has_orig_blk = has_orig_blk or orig_blk
        if still_blk:
            remaining.append(cm_decisions.AuditFinding(severity=sev, title=title, location=f"{fpath}:{line}" if isinstance(line, int) and line >= 1 else fpath, detail="", lane=p_ln, finding_id=fid, title_is_sanitized=True, blocking=True, head_sha=p_sha if _FULL_SHA_RE.fullmatch(p_sha) else ""))
    if not has_orig_blk or (env is not None and not env[0].issubset(seen)):
        return None
    return tuple(remaining)


def is_blocked_publication_advisory_only(
    comment: Mapping[str, Any], marker: Mapping[str, Any], *, lane: str, head_sha: str = "",
    latest_base_change_at: str = "",
    base_blocker_severities: Sequence[str] | frozenset[str] = cm_config.VALID_BLOCKER_SEVERITIES,
    effective_blocker_severities: Sequence[str] | frozenset[str] = cm_config.VALID_BLOCKER_SEVERITIES,
) -> bool:
    """Return True iff a complete, non-truncated blocked publication comment has zero findings still blocking under `effective_blocker_severities`."""
    base_sevs, eff_sevs = frozenset(base_blocker_severities), frozenset(effective_blocker_severities)
    if not cm_config.MANDATORY_BLOCKER_SEVERITIES.issubset(eff_sevs) or eff_sevs >= base_sevs:
        return False
    rem = _parse_blocked_publication_findings(comment, marker, lane=lane, latest_base_change_at=latest_base_change_at, base_sevs=base_sevs, eff_sevs=eff_sevs, head_sha=head_sha)
    return rem is not None and not rem


def effective_snapshot_blocker_severities(snapshot: Any, changed_paths: Sequence[str] | None = None, *, protected_paths: Sequence[str] = ()) -> tuple[str, ...]:
    policy = snapshot.repo_policy
    if policy is None or policy.policy_error is not None:
        return cm_config.VALID_BLOCKER_SEVERITIES
    base = policy.blocker_severities
    if snapshot.changed_files_incomplete or changed_paths is None or not snapshot.default_branch or snapshot.base_ref != snapshot.default_branch:
        return cm_config.VALID_BLOCKER_SEVERITIES
    if policy.docs_only_severities is not None and policy.gate_publisher == "cloud_app":
        docs_set, base_set, docs_paths = frozenset(policy.docs_only_severities), frozenset(base), _snapshot_docs_only_paths(snapshot)
        if docs_paths is not None and tuple(changed_paths) == docs_paths and cm_config.MANDATORY_BLOCKER_SEVERITIES.issubset(docs_set) and docs_set.issubset(base_set) and is_strictly_docs_only_pr(docs_paths, protected_paths=(*policy.protected_paths, *protected_paths)):
            return tuple(s for s in cm_config.VALID_BLOCKER_SEVERITIES if s in docs_set)
    if "P2" in base:
        return cm_config.VALID_BLOCKER_SEVERITIES
    _, eff, _ = cm_config.resolve_live_blocker_policy(policy.policy_profile, None, frozenset(base), changed_paths)
    return tuple(s for s in cm_config.VALID_BLOCKER_SEVERITIES if s in eff)


def collect_publication_signals(snapshot: Any, *, trusted_audit_authors: frozenset[str], exact_head_verdicts: Mapping[str, str], collect_p2_history: bool, parse_binding: Callable[..., Any], is_attested: Callable[..., bool], norm_lane: Callable[[str], str], allow_solo_owner_self: bool = False, repo_owner: str = "", allow_solo_org: bool = False, is_trusted_check_run: Callable[[Mapping[str, Any]], bool] | None = None, blocker_severities: Sequence[str] | frozenset[str] | None = None) -> tuple[frozenset[str], bool, tuple[P2RoundEntry, ...], frozenset[str]]:
    target_sha, owners = snapshot.head_sha.lower(), merge_decision_authorities(snapshot.repo_policy.owner_logins if snapshot.repo_policy is not None else (), snapshot.owner_logins)
    base_blk_sevs = snapshot.repo_policy.blocker_severities if snapshot.repo_policy is not None else cm_config.VALID_BLOCKER_SEVERITIES
    blk_sevs = tuple(blocker_severities) if blocker_severities is not None else base_blk_sevs
    decision_records, protected_waived = collect_trusted_decisions(snapshot.comments, authorities=effective_decision_authorities(snapshot, owners=owners), owner_authorities=owners, head_sha=target_sha, pr_author=snapshot.author, base_ref=snapshot.base_ref, base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at, allow_solo_owner_self=allow_solo_owner_self, repo_owner=repo_owner, allow_solo_org=allow_solo_org)
    trusted_lower, latest_head, p2_entries, comment_slots = {a.lower() for a in trusted_audit_authors}, {}, [], {}
    for idx, c in enumerate(snapshot.comments):
        if str(((c.get("user") or {}).get("login")) or "").strip().lower() == "github-actions[bot]" and "github-actions[bot]" in trusted_lower and (parsed := parse_binding(c, repo_id=snapshot.repo_id, pr_number=snapshot.pr_number, head_sha=None if collect_p2_history else target_sha)) is not None:
            marker, run_id, comment_id, _ = parsed
            if is_attested(snapshot, body=(body := str(c.get("body") or "")), run_id=run_id, comment_id=comment_id, target_head_sha=(rsha := str(marker.get("head_sha_start") or "").lower())) and (lane := norm_lane(raw_lane := str(marker.get("lane") or ""))) and (vval := str(marker.get("verdict") or "").strip().upper()) in {"PASS", "BLOCKED"}:
                c_waived = rsha == target_sha and vval == "BLOCKED" and (is_blocked_publication_waived(c, marker, lane=raw_lane, decision_records=decision_records, latest_base_change_at=snapshot.latest_base_change_at, blocker_severities=blk_sevs, base_blocker_severities=base_blk_sevs, head_sha=target_sha) or is_blocked_publication_advisory_only(c, marker, lane=raw_lane, head_sha=target_sha, latest_base_change_at=snapshot.latest_base_change_at, base_blocker_severities=base_blk_sevs, effective_blocker_severities=blk_sevs))
                sk = (marker.get("created_at") if type(marker.get("created_at")) is int else 0, comment_id, idx)
                if collect_p2_history and _after_base_change(c, snapshot.latest_base_change_at) and _after_base_change({"created_at": (ts := utc_iso_from_epoch(marker.get("created_at"), str(c.get("created_at") or "")))}, snapshot.latest_base_change_at):
                    if (rsha, lane) not in comment_slots or sk >= comment_slots[(rsha, lane)][0]:
                        comment_slots[(rsha, lane)] = (sk, len(p2_entries))
                    if c_waived and exact_head_verdicts.get(lane) == "pass":
                        p2_entries.append(P2RoundEntry(rsha, lane, "pass", 0, 0, 0, (), (), (), ts, comment_id, idx))
                    else:
                        p2_entries.append(P2RoundEntry(rsha, lane, "pass" if vval == "PASS" else "blocked", *extract_p2_round_findings(marker, body=body), ts, comment_id, idx))
                if rsha == target_sha and sk >= (latest_head[lane][0] if lane in latest_head else (-1, -1, -1)):
                    latest_head[lane] = (sk, c_waived, vval == "BLOCKED" and not c_waived)
    waived_lanes, pub_blocked_lanes = {ln for ln, (_sk, w, _b) in latest_head.items() if w and exact_head_verdicts.get(ln) == "pass"}, {ln for ln, (_sk, _w, b) in latest_head.items() if b}
    for ln in (pub_blocked_lanes if collect_p2_history else ()):
        if (target_sha, ln) not in comment_slots: comment_slots[(target_sha, ln)], _ = ((0, 0, 0), len(p2_entries)), p2_entries.append(P2RoundEntry(target_sha, ln, "blocked", *_FAIL_CLOSED_FINDINGS, "1970-01-01T00:00:01Z", 0, 0))  # noqa: E701
    if is_trusted_check_run is not None:
        cr_head = _latest_trusted_check_runs(snapshot.check_runs, target_sha=target_sha, is_trusted_check_run=is_trusted_check_run, norm_lane=norm_lane, expected_pr_number=snapshot.pr_number)
        cr_hist = _latest_trusted_check_runs((*(getattr(snapshot, "p2_historical_check_runs", ()) or ()), *(r for r in snapshot.check_runs if isinstance(r, Mapping) and str(r.get("head_sha") or "").strip().lower() not in {"", target_sha})), target_sha=None, is_trusted_check_run=is_trusted_check_run, norm_lane=norm_lane, expected_pr_number=snapshot.pr_number) if collect_p2_history else {}
        def _append_cr_p2(rsha: str, lane: str, verdict: str, counts: tuple[Any, ...], ts: str, rid: int, idx: int) -> None:
            entry = P2RoundEntry(rsha, lane, verdict, *counts, ts, rid, idx)
            if (rsha, lane) in comment_slots:
                ci, prev = comment_slots[(rsha, lane)][1], p2_entries[comment_slots[(rsha, lane)][1]]
                if (verdict == "pass" and prev.verdict == "blocked") or (verdict == "blocked" and (entry.p0 > 0 or entry.p1 > 0 or prev.p0 > 0 or prev.p1 > 0 or prev.verdict != "blocked" or set(prev.finding_ids) != set(entry.finding_ids))):
                    p2_entries[ci], entry = P2RoundEntry(prev.head_sha, prev.lane, "blocked", *_FAIL_CLOSED_FINDINGS, prev.timestamp, prev.comment_id, prev.order_index), P2RoundEntry(rsha, lane, "blocked", *_FAIL_CLOSED_FINDINGS, ts, rid, idx)
            p2_entries.append(entry)
        for (rsha, lane), ((_st, rid, idx), run) in (*cr_hist.items(), *cr_head.items()):
            is_fail, ts = (str(run.get("status") or "").lower() == "completed" and str(run.get("conclusion") or "").lower() == "failure"), _valid_check_run_ts(run)
            if rsha == target_sha and is_fail:
                if is_blocked_check_run_waived(run, lane=lane, pr_number=snapshot.pr_number, head_sha=target_sha, decision_records=decision_records, norm_lane=norm_lane, latest_base_change_at=snapshot.latest_base_change_at, blocker_severities=blk_sevs, base_blocker_severities=base_blk_sevs) or is_blocked_check_run_advisory_only(run, lane=lane, pr_number=snapshot.pr_number, head_sha=target_sha, norm_lane=norm_lane, latest_base_change_at=snapshot.latest_base_change_at, base_blocker_severities=base_blk_sevs, effective_blocker_severities=blk_sevs):
                    if exact_head_verdicts.get(lane) == "pass":
                        waived_lanes.add(lane)
                        if collect_p2_history and ts: _append_cr_p2(rsha, lane, "pass", (0, 0, 0, (), (), ()), ts, rid, idx)  # noqa: E701
                    continue
                if ts and _check_run_after_base_change(run, snapshot.latest_base_change_at) and (rows := parse_check_run_findings(run, expected_lane=lane, expected_pr_number=snapshot.pr_number, norm_lane=norm_lane, blocker_severities=blk_sevs)) is not None:
                    pub_blocked_lanes.add(lane)
                    if collect_p2_history: _append_cr_p2(rsha, lane, "blocked", _p2_counts_from_rows(rows), ts, rid, idx)  # noqa: E701
                elif collect_p2_history: _append_cr_p2(rsha, lane, "blocked", _FAIL_CLOSED_FINDINGS, ts or "1970-01-01T00:00:01Z", rid, idx)  # noqa: E701
            elif collect_p2_history and _check_run_after_base_change(run, snapshot.latest_base_change_at):
                if ts and _check_run_header_matches(run, expected_lane=lane, expected_pr_number=snapshot.pr_number, expected_verdict="pass", norm_lane=norm_lane)[0]: _append_cr_p2(rsha, lane, "pass", (0, 0, 0, (), (), ()), ts, rid, idx)  # noqa: E701
                elif ts and is_fail and (rows := parse_check_run_findings(run, expected_lane=lane, expected_pr_number=snapshot.pr_number, norm_lane=norm_lane, blocker_severities=blk_sevs)) is not None: _append_cr_p2(rsha, lane, "blocked", _p2_counts_from_rows(rows), ts, rid, idx)  # noqa: E701
                else: _append_cr_p2(rsha, lane, "blocked", _FAIL_CLOSED_FINDINGS, ts or "1970-01-01T00:00:01Z", rid, idx)  # noqa: E701
    return frozenset(waived_lanes), protected_waived, tuple(p2_entries), frozenset(pub_blocked_lanes)
