"""Live gate bridge for fail-closed bounded P2-cap graduation (#1252)."""

from __future__ import annotations

from dataclasses import dataclass
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable, Collection, Mapping, Sequence

from . import audit_labeler_lib, audit_publication, decisions as cm_decisions, yaml_subset
from .p2_cap import AuditRoundRecord, P2_CAP_GRADUATION_MARKER_PREFIX, P2FollowupFinding, _FULL_SHA_RE, _parse_timestamp, evaluate_p2_cap, single_lane_p2_convergence_rounds
from .p2_graduation import CommandRunner, FollowupIssueComment, GhP2GraduationIO, P2_OWNER_CHECKIN_MARKER_PREFIX, P2GraduationIO, _check_int, _check_repo, _check_sha, _default_runner, _normalize_trusted_authors, _truncate_desc, execute_p2_graduation, format_p2_owner_checkin_comment

try:
    from .config import DEFAULT_P2_FOLLOWUP_ISSUE, DEFAULT_P2_LIMIT_REQUIRE_OWNER, DEFAULT_PROTECTED_PATHS, P2CapConfig, effective_blocker_severities_from_config, matched_protected_paths, p2_cap_config_from_config, parse_p2_followup_issue, parse_p2_limit_require_owner, parse_p2_round_limit, parse_protected_paths
except ImportError:  # pragma: no cover - standalone tools/ copy fallback
    DEFAULT_P2_LIMIT_REQUIRE_OWNER, DEFAULT_P2_FOLLOWUP_ISSUE = False, "auto"
    DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (".github/workflows/", "code-mower.yml", "CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS", ".code-mower/")
    _POS_INT_RE = re.compile(r"^[1-9][0-9]*$")
    _PROFILE_BLOCKERS = {"solo": frozenset({"P0", "P1"}), "team": frozenset({"P0", "P1", "P2"}), "regulated": frozenset({"P0", "P1", "P2"})}
    def effective_blocker_severities_from_config(
        config: Mapping[str, Any],
        *,
        include_path_escalations: bool = True,
        path_profile_rules: Mapping[str, str] | None = None,
    ) -> frozenset[str]:
        raw_audit = config.get("audit")
        if not isinstance(raw_audit, Mapping):
            return frozenset({"P0", "P1", "P2"})
        parsed: frozenset[str] | None = None
        if "blocker_severities" in raw_audit:
            raw_bs = raw_audit.get("blocker_severities")
            if not isinstance(raw_bs, list) or not all(isinstance(s, str) and s.strip() for s in raw_bs):
                raise ValueError("audit.blocker_severities must be a list of severities")
            parsed = frozenset(s.strip().upper() for s in raw_bs)
        prof: frozenset[str] | None = None
        if "policy_profile" in raw_audit:
            raw_prof = raw_audit.get("policy_profile")
            if not isinstance(raw_prof, str) or raw_prof.strip().lower() not in _PROFILE_BLOCKERS:
                raise ValueError("audit.policy_profile must be a valid policy profile")
            prof = _PROFILE_BLOCKERS[raw_prof.strip().lower()]
        base = (parsed | prof if prof is not None else parsed) if parsed is not None else (prof or frozenset({"P0", "P1", "P2"}))
        if not include_path_escalations:
            return base
        # Built-in critical-path escalation promotes matching PRs to regulated (P0/P1/P2).
        escalated = set(base) | _PROFILE_BLOCKERS["regulated"]
        if path_profile_rules:
            for raw_p in path_profile_rules.values():
                if not isinstance(raw_p, str) or raw_p.strip().lower() not in _PROFILE_BLOCKERS:
                    raise ValueError("path_profile_rules must map to valid policy profiles")
                escalated |= _PROFILE_BLOCKERS[raw_p.strip().lower()]
        return frozenset(escalated)
    @dataclass(frozen=True)
    class P2CapConfig:  # type: ignore[no-redef]
        p2_round_limit: int | None = 4
        p2_limit_require_owner: bool = False
        p2_followup_issue: str | int = "auto"
        protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS
    def parse_p2_round_limit(raw: Any, *, field_name: str = "audit.p2_round_limit") -> int | None:
        if raw is None:
            return None
        if not isinstance(raw, bool) and isinstance(raw, int) and raw >= 1:
            return raw
        if isinstance(raw, str) and _POS_INT_RE.fullmatch(raw):
            return int(raw, 10)
        raise ValueError(f"{field_name} must be an integer >= 1 or null")
    def parse_p2_limit_require_owner(raw: Any, *, field_name: str = "audit.p2_limit_require_owner") -> bool:
        if not isinstance(raw, bool):
            raise ValueError(f"{field_name} must be true or false")
        return raw
    def parse_p2_followup_issue(raw: Any, *, field_name: str = "audit.p2_followup_issue") -> str | int:
        if isinstance(raw, str) and raw == "auto":
            return "auto"
        if not isinstance(raw, bool) and isinstance(raw, int) and raw >= 1:
            return raw
        if isinstance(raw, str) and _POS_INT_RE.fullmatch(raw):
            return int(raw, 10)
        raise ValueError(f"{field_name} must be 'auto' or a positive integer issue number")
    def parse_protected_paths(raw: Any, *, field_name: str = "audit.protected_paths") -> tuple[str, ...]:
        if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, (list, tuple)) or any(not isinstance(x, str) or not x or x != x.strip() or "\\" in x or x.startswith("/") or "//" in x or any(ord(c) < 32 or ord(c) == 127 or c in "*?[]" for c in x) or not (b := x[:-1] if x.endswith("/") else x) or any(s in {"", ".", ".."} for s in b.split("/")) for x in raw):
            raise ValueError(f"{field_name} must be a list of relative POSIX paths")
        return tuple(dict.fromkeys(raw))
    def matched_protected_paths(changed_paths: Sequence[str], protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS) -> tuple[str, ...]:
        rules = parse_protected_paths(tuple(protected_paths), field_name="protected_paths")
        if any(not isinstance(p, str) or not p or p != p.strip() or "\\" in p or p.startswith("/") or p.endswith("/") or "//" in p or any(ord(c) < 32 or ord(c) == 127 for c in p) or any(s in {"", ".", ".."} for s in p.split("/")) for p in changed_paths):
            raise ValueError("invalid changed path")
        return tuple(sorted({p for p in changed_paths if any((p.casefold().startswith(rcf) or p.casefold() == rcf.rstrip("/")) if (rcf := r.casefold()).endswith("/") else (p.casefold() == rcf or p.casefold().startswith(f"{rcf}/")) for r in rules)}))
    def p2_cap_config_from_config(config: Mapping[str, Any]) -> P2CapConfig:
        raw_audit = config.get("audit") or {}
        if not isinstance(raw_audit, Mapping):
            raise ValueError("audit must be a mapping")
        raw_prof = raw_audit.get("policy_profile", "team") if "policy_profile" in raw_audit else "team"
        if not isinstance(raw_prof, str) or (prof_name := raw_prof.strip().lower()) not in _PROFILE_BLOCKERS:
            raise ValueError("audit.policy_profile must be solo, team, or regulated")
        default_limit = {"solo": 2, "team": 4, "regulated": 6}[prof_name]
        return P2CapConfig(parse_p2_round_limit(raw_audit["p2_round_limit"]) if "p2_round_limit" in raw_audit else default_limit, parse_p2_limit_require_owner(raw_audit["p2_limit_require_owner"]) if "p2_limit_require_owner" in raw_audit else (prof_name == "regulated"), parse_p2_followup_issue(raw_audit["p2_followup_issue"]) if "p2_followup_issue" in raw_audit else "auto", parse_protected_paths(raw_audit["protected_paths"]) if "protected_paths" in raw_audit else DEFAULT_PROTECTED_PATHS)

P2_CAP_OWNER_DECISION_MARKER_PREFIX = "<!-- CODE_MOWER_P2_CAP_OWNER_DECISION:"
P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX = "<!-- CODE_MOWER_P2_OWNER_CHECKIN_SCOPE:"
_GATE_SHADOW_CONTEXT = "code-mower/gate-shadow"
_GATE_WORKFLOW_BASENAMES = frozenset({"code-mower-gate.yml", "code-mower-gate.yaml", "code-mower-gate-reusable.yml", "code-mower-gate-reusable.yaml", "code-mower.yml", "code-mower.yaml"})
_KNOWN_LANE_PREFIXES = ("claude", "codex", "gemini", "grok", "devin", "devin-cli", "cursor", "coderabbit", "antigravity", "hermes", "local-llm")
_KNOWN_LANE_WORKFLOW_SUFFIXES = ("-audit", "-audit-labeler", "-audit-bridge", "-audit-clear-stale", "-clear-stale", "-review-labeler", "-reviewer-labeler", "-review-clear-stale")
_AUXILIARY_WORKFLOW_BASENAMES = frozenset({
    f"{stem}.{ext}"
    for stem in (
        "needs-owner-notify",
        "code-mower-agent-pr-labeler",
        "code-mower-fix-round-dispatch",
        "code-mower-gate-health",
        "review-clear-stale",
        "audit-label-cleanup",
        "trailer-comment-labeler",
        "builder-provenance",
        "builder-lineage-producer",
        "blind-review-artifacts-dry-run",
        "code-mower-standalone-shadow",
        "private-standalone-shadow",
        "hosted-bridge",
        "saas-reviewer-labeler",
        "dispatch-lanes",
        "lane-mac-runner",
        "local-cli-audit",
        "local-audit-publication",
        "local-audit-request",
        "weekly-status",
        *(f"{lane}{suf}" for lane in _KNOWN_LANE_PREFIXES for suf in _KNOWN_LANE_WORKFLOW_SUFFIXES),
    )
    for ext in ("yml", "yaml")
})
_GATE_CHECK_NAMES = frozenset({"publish code mower gate status", "code-mower/gate", _GATE_SHADOW_CONTEXT})
_CI_OK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_CI_ACTIVE_PENDING_STATUSES = frozenset({"queued", "in_progress", "requested", "pending"})
_CI_PENDING_STATUSES = _CI_ACTIVE_PENDING_STATUSES | frozenset({"waiting"})
_FAIL_CLOSED_FINDINGS = (1, 0, 0, (), (), ())
_UNSAFE_OWNER_LABEL_CHARS = frozenset({"'", '"', "$", "`"})
_SAFE_APP_SLUG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?$")
_WORKFLOW_PATH_SLASH_REF_RE = re.compile(r"^((?:[^/@]+/[^/@]+/)?\.github/workflows/[^/]+\.ya?ml)@[^/]*/.*$", re.IGNORECASE)
_WORKFLOW_PATH_AMBIGUOUS_RE = re.compile(r"^(?:[^/@]+/[^/@]+/)?\.github/workflows/[^/]+\.ya?ml@[^/]*\.ya?ml(?:$|@)", re.IGNORECASE)
_WORKFLOW_PATH_RE = re.compile(r"^((?:[^/@]+/[^/@]+/)?\.github/workflows/[^/]+\.ya?ml)(?:@.*)?$", re.IGNORECASE)


def _strip_slash_workflow_ref(path: object) -> str:
    text = str(path or "").strip()
    if not text:
        return ""
    if (match := _WORKFLOW_PATH_SLASH_REF_RE.match(text)) is not None:
        return match.group(1)
    return text


def _is_ambiguous_workflow_path(path: object) -> bool:
    """Return True when an API workflow path could be either a literal `.yml@*.yml` file or a `.yml` workflow on a slashless `.yml` ref."""
    return bool(_WORKFLOW_PATH_AMBIGUOUS_RE.match(_strip_slash_workflow_ref(path)))


def _normalize_workflow_path(path: object) -> str:
    """Strip any trailing GitHub `@<ref>` suffix from an Actions API workflow path without crossing `/`."""
    text = _strip_slash_workflow_ref(path)
    if not text:
        return ""
    if (match := _WORKFLOW_PATH_RE.match(text)) is not None:
        return match.group(1)
    return text.split("@", 1)[0] if "@" in text else text


def _check_owner_label(label: object) -> str:
    if not isinstance(label, str) or not label or label != label.strip() or len(label) > 100 or any(ord(c) < 32 or ord(c) == 127 or c in _UNSAFE_OWNER_LABEL_CHARS for c in label):
        raise ValueError("owner_decision_label must be a valid non-empty label without control or shell-quote characters")
    return label


@dataclass(frozen=True)
class P2GateDecision:
    """Gate status override produced when bounded P2-cap graduation triggers."""
    gate_state: str
    gate_description: str
    action: str
    followup_issue_ref: str | None = None
    counted_rounds: int = 0
    limit: int | None = None


def _normalize_ci_workflows(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        raise ValueError("ci_workflows must be a list of workflow names")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() or item != item.strip() or len(item) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in item):
            raise ValueError(f"invalid ci_workflows entry: {item!r}")
        if item not in out:
            out.append(item)
    return tuple(out)


_UNSUPPORTED_BRANCH_GLOB_CHARS = frozenset("?[]+\\")
_CONDITIONAL_CI_KEYS = frozenset({"path", "branches", "branches_ignore", "paths", "paths_ignore"})


def _gha_glob_to_regex(pat: str) -> str:
    collapsed = re.sub(r"(^|/)\*\*(?:/\*\*)+(/|$)", r"\1**\2", re.sub(r"\*{2,}", "**", pat))
    return re.sub(r"(?:^|(?<=/))\*\*/|\*\*|\*|.", lambda m: "(?:.*/)?" if m.group(0) == "**/" else (".*" if m.group(0) == "**" else ("[^/]*" if m.group(0) == "*" else re.escape(m.group(0)))), collapsed, flags=re.S)


def _gha_branches_match(patterns: Sequence[str], target_branch: str) -> bool:
    matched = False
    for raw in patterns:
        neg, pat = raw.startswith("!"), raw[1:] if raw.startswith("!") else raw
        if pat and re.fullmatch(_gha_glob_to_regex(pat), target_branch):
            matched = not neg
    return matched


def _normalize_gha_filter_patterns(raw: Any, *, field: str, is_path: bool = False) -> tuple[str, ...]:
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence) or not raw or len(raw) > 100:
        raise ValueError(f"{field} must be a non-empty list of patterns")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() or item != item.strip() or len(item) > 200 or item == "!" or any(ord(c) < 32 or ord(c) == 127 or c in _UNSUPPORTED_BRANCH_GLOB_CHARS for c in item):
            raise ValueError(f"invalid {field} pattern: {item!r}")
        core = item[1:] if item.startswith("!") else item
        if not core or core.startswith("!") or (is_path and (core.startswith(("/", "./")) or ".." in core.split("/"))):
            raise ValueError(f"invalid {field} pattern: {item!r}")
        out.append(item)
    if all(p.startswith("!") for p in out):
        raise ValueError(f"{field} must include at least one positive pattern")
    return tuple(out)


def _normalize_conditional_ci_workflows(raw: Any) -> tuple[dict[str, Any], ...]:
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence) or len(raw) > 100:
        raise ValueError("conditional_ci_workflows must be a list of workflow descriptors")
    out: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping) or (set(item) - _CONDITIONAL_CI_KEYS):
            raise ValueError("invalid conditional_ci_workflows descriptor")
        wf_path = item.get("path")
        if not isinstance(wf_path, str) or not wf_path.startswith(".github/workflows/") or wf_path != wf_path.strip() or len(wf_path) > 200 or ".." in Path(wf_path).parts or "\\" in wf_path or any(ord(c) < 32 or ord(c) == 127 for c in wf_path) or wf_path in seen_paths:
            raise ValueError(f"invalid conditional_ci_workflows path: {wf_path!r}")
        has_b, has_bi = "branches" in item, "branches_ignore" in item
        has_p, has_pi = "paths" in item, "paths_ignore" in item
        if (has_b and has_bi) or (has_p and has_pi) or not (has_b or has_bi or has_p or has_pi):
            raise ValueError(f"invalid conditional_ci_workflows filters for {wf_path!r}")
        entry: dict[str, Any] = {"path": wf_path}
        if has_b:
            entry["branches"] = list(_normalize_gha_filter_patterns(item["branches"], field="branches"))
        elif has_bi:
            entry["branches_ignore"] = list(_normalize_gha_filter_patterns(item["branches_ignore"], field="branches_ignore"))
        if has_p:
            entry["paths"] = list(_normalize_gha_filter_patterns(item["paths"], field="paths", is_path=True))
        elif has_pi:
            entry["paths_ignore"] = list(_normalize_gha_filter_patterns(item["paths_ignore"], field="paths_ignore", is_path=True))
        seen_paths.add(wf_path)
        out.append(entry)
    return tuple(out)


def _conditional_workflows_need_files(conditional_wfs: Sequence[Mapping[str, Any]], *, base_ref: str | None) -> bool:
    norm_base = base_ref.strip() if isinstance(base_ref, str) else ""
    for wf in conditional_wfs:
        if "paths" not in wf and "paths_ignore" not in wf:
            continue
        if "branches" in wf and (not norm_base or not _gha_branches_match(wf["branches"], norm_base)):
            continue
        if "branches_ignore" in wf and (not norm_base or _gha_branches_match(wf["branches_ignore"], norm_base)):
            continue
        return True
    return False


def _matching_conditional_ci_workflows(
    conditional_wfs: Sequence[Mapping[str, Any]],
    *,
    base_ref: str | None,
    changed_files: Sequence[str] | None,
) -> tuple[str, ...] | None:
    """Resolve conditional PR CI workflow paths matching base_ref and changed_files; fail closed to None if unresolvable."""
    try:
        entries = _normalize_conditional_ci_workflows(conditional_wfs)
    except ValueError:
        return None
    if not entries:
        return ()
    norm_base = base_ref.strip() if isinstance(base_ref, str) else ""
    norm_files: tuple[str, ...] | None = None
    if changed_files is not None:
        if isinstance(changed_files, (str, bytes, bytearray)) or any(not _valid_file_path(f) or not f.removeprefix("./") for f in changed_files):
            return None
        norm_files = tuple(f.removeprefix("./") for f in changed_files)
    matched: list[str] = []
    for wf in entries:
        if ("branches" in wf or "branches_ignore" in wf) and not norm_base:
            return None
        if ("branches" in wf and not _gha_branches_match(wf["branches"], norm_base)) or ("branches_ignore" in wf and _gha_branches_match(wf["branches_ignore"], norm_base)):
            continue
        if ("paths" in wf or "paths_ignore" in wf) and norm_files is None:
            return None
        if ("paths" in wf and not any(_gha_branches_match(wf["paths"], fn) for fn in norm_files or ())) or ("paths_ignore" in wf and not any(not _gha_branches_match(wf["paths_ignore"], fn) for fn in norm_files or ())):
            continue
        matched.append(wf["path"])
    return tuple(matched)


def _normalize_ci_default_branches(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence) or not raw or any(not isinstance(x, str) or not x.strip() or x != x.strip() or len(x) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in x) for x in raw):
        raise ValueError("ci_default_branches must be a non-empty list of branch names")
    return tuple(dict.fromkeys(raw))


def p2_cap_json_from_config(config: Mapping[str, Any], *, owner_decision_label: str = "", ci_workflows: Sequence[str] | None = None, ci_default_branches: Sequence[str] | None = None, conditional_ci_workflows: Sequence[Mapping[str, Any]] | None = None, ci_discovery_incomplete: bool = False, fail_closed_limit: bool = False) -> str:
    """Serialize validated P2-cap gate configuration for workflow env injection."""
    if not isinstance(ci_discovery_incomplete, bool) or not isinstance(fail_closed_limit, bool):
        raise ValueError("ci_discovery_incomplete and fail_closed_limit must be booleans")
    cfg = p2_cap_config_from_config(config)
    effective_limit = None if "P2" not in effective_blocker_severities_from_config(config) else cfg.p2_round_limit
    emitted_limit = None if (effective_limit is None or ci_discovery_incomplete or fail_closed_limit) else effective_limit
    lbl = _check_owner_label(owner_decision_label.strip()) if owner_decision_label and owner_decision_label.strip() else ""
    payload: dict[str, Any] = {"owner_decision_label": lbl, "p2_followup_issue": cfg.p2_followup_issue, "p2_limit_require_owner": cfg.p2_limit_require_owner, "p2_round_limit": emitted_limit}
    if effective_limit is not None and ci_workflows is not None:
        payload["ci_workflows"] = list(_normalize_ci_workflows(ci_workflows))
    if effective_limit is not None and ci_default_branches:
        payload["ci_default_branches"] = list(_normalize_ci_default_branches(ci_default_branches))
    if effective_limit is not None and conditional_ci_workflows is not None:
        if norm_cond := _normalize_conditional_ci_workflows(conditional_ci_workflows):
            payload["conditional_ci_workflows"] = list(norm_cond)
    if effective_limit is not None and ci_discovery_incomplete:
        payload["ci_discovery_incomplete"] = True
    if effective_limit is not None and cfg.protected_paths != DEFAULT_PROTECTED_PATHS:
        payload["protected_paths"] = list(cfg.protected_paths)
    raw_audit = config.get("audit")
    if emitted_limit is not None and isinstance(raw_audit, Mapping) and isinstance(raw_prof := raw_audit.get("policy_profile"), str) and raw_prof.strip().lower() == "solo":
        payload["policy_profile"] = "solo"
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def parse_p2_cap_json(raw: str | Mapping[str, Any] | None) -> tuple[P2CapConfig, str, tuple[str, ...] | None] | None:
    """Parse and strictly validate CODE_MOWER_P2_CAP_JSON; fail closed to None."""
    if raw is None:
        return None
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, Mapping) or "p2_round_limit" not in data or not isinstance(raw_lbl := data.get("owner_decision_label", ""), str):
            return None
        limit = parse_p2_round_limit(data["p2_round_limit"])
        req_owner = parse_p2_limit_require_owner(data["p2_limit_require_owner"]) if "p2_limit_require_owner" in data else DEFAULT_P2_LIMIT_REQUIRE_OWNER
        followup = parse_p2_followup_issue(data["p2_followup_issue"]) if "p2_followup_issue" in data else DEFAULT_P2_FOLLOWUP_ISSUE
        prot_paths = parse_protected_paths(data["protected_paths"]) if "protected_paths" in data else DEFAULT_PROTECTED_PATHS
        ci_wfs = _normalize_ci_workflows(data["ci_workflows"]) if "ci_workflows" in data else None
        if "ci_default_branches" in data:
            _normalize_ci_default_branches(data["ci_default_branches"])
        if "conditional_ci_workflows" in data:
            _normalize_conditional_ci_workflows(data["conditional_ci_workflows"])
        if "ci_discovery_incomplete" in data and not isinstance(data["ci_discovery_incomplete"], bool):
            return None
        if "policy_profile" in data:
            raw_prof = data["policy_profile"]
            if not isinstance(raw_prof, str) or raw_prof.strip().lower() not in {"solo", "team", "regulated"}:
                return None
        return P2CapConfig(limit, req_owner, followup, prot_paths), (_check_owner_label(raw_lbl) if raw_lbl else ""), ci_wfs
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def _non_bool_int(val: object) -> int | None:
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _runner_with_token(token: str | None) -> CommandRunner:
    if not token:
        return _default_runner
    env = {**os.environ, "GH_TOKEN": token}
    return lambda cmd, stdin_text, timeout: subprocess.run(list(cmd), input=stdin_text, capture_output=True, text=True, check=False, timeout=timeout, env=env)


def _extract_p2_items(raw_items: Sequence[Mapping[str, Any]], lane_id: str) -> tuple[int, int, int, tuple[str, ...], tuple[tuple[str, str], ...], tuple[P2FollowupFinding, ...]]:
    p0 = p1 = p2 = 0
    fids, ffiles, findings = [], [], []
    for item in raw_items:
        sev = str(item.get("severity") or "").strip().upper()
        p0, p1 = p0 + (sev == "P0"), p1 + (sev == "P1")
        if sev == "P2":
            p2 += 1
            fid, path, raw_line = str(item.get("finding_id") or "").strip(), str(item.get("file") or "").strip(), _non_bool_int(item.get("line"))
            if fid:
                fids.append(fid)
                if path:
                    ffiles.append((fid, path))
                findings.append(P2FollowupFinding(fid, path, raw_line if raw_line and raw_line > 0 else None, str(item.get("title") or "").strip(), lane_id))
    return p0, p1, p2, tuple(fids), tuple(ffiles), tuple(findings)


def _is_metadata_only_publication(body: str) -> bool:
    if audit_publication.MARKER not in body:
        return False
    try:
        meta = audit_publication.metadata(body)
    except Exception:
        return False
    return isinstance(meta, Mapping) and not isinstance(meta.get("findings"), list)


def _has_complete_findings_marker(body: str) -> bool:
    match = audit_publication.AUDIT_FINDINGS_MARKER_RE.search(body)
    if match is None or not (token := match.group(1)) or len(token) > 64 * 1024:
        return False
    try:
        import base64
        raw = base64.urlsafe_b64decode((token + "=" * (-len(token) % 4)).encode("ascii"))
        if len(raw) > 64 * 1024:
            return False
        payload = audit_publication.decode(raw.decode("utf-8"), 64 * 1024)
    except Exception:
        return False
    return isinstance(payload, Mapping) and payload.get("complete") is True and isinstance(payload.get("findings"), list)


def _parse_audit_comment_findings(body: str, *, verdict: str, lane_id: str) -> tuple[int, int, int, tuple[str, ...], tuple[tuple[str, str], ...], tuple[P2FollowupFinding, ...]]:
    if audit_publication.MARKER in body:
        try:
            meta = audit_publication.metadata(body)
        except Exception:
            return _FAIL_CLOSED_FINDINGS
        raw_f, total = meta.get("findings"), _non_bool_int(meta.get("findings_total"))
        has_list = isinstance(raw_f, list)
        truncated = bool(meta.get("findings_truncated")) or (total is not None and has_list and total > len(raw_f))
        if not has_list or truncated or any(not isinstance(i, Mapping) for i in raw_f):
            return _FAIL_CLOSED_FINDINGS
        parsed = _extract_p2_items(raw_f, lane_id)
        if verdict == "done" and str(meta.get("verdict") or "").upper() == "PASS":
            return parsed
        return _FAIL_CLOSED_FINDINGS if parsed[:3] == (0, 0, 0) else parsed

    header_m = audit_publication.FINDING_COUNTS_HEADER_RE.search(body)
    marker_items, marker_incomplete = audit_publication._extract_marker_findings(body)
    marker_matches = audit_publication.AUDIT_FINDINGS_MARKER_RE.findall(body)
    has_marker_tag = len(marker_matches) == 1
    if ("CODE_MOWER_AUDIT_FINDINGS" in body.upper() and not has_marker_tag) or (has_marker_tag and not _has_complete_findings_marker(body)):
        marker_incomplete = True
    raw_items = marker_items or audit_publication._extract_bullet_findings(body)
    has_omitted = bool(audit_publication.OMITTED_FINDINGS_RE.search(body) or audit_publication.COMMENT_TRUNCATED_RE.search(body))
    item_p0, item_p1, item_p2, fids, ffiles, findings = _extract_p2_items(raw_items, lane_id)
    if verdict == "done":
        if marker_incomplete or has_omitted or (header_m is None and not has_marker_tag):
            return _FAIL_CLOSED_FINDINGS
        p0, p1, p2 = (int(header_m.group(1)), int(header_m.group(2)), int(header_m.group(3))) if header_m else (0, 0, 0)
        return max(p0, item_p0), max(p1, item_p1), max(p2, item_p2), fids, ffiles, findings
    if header_m:
        p0, p1, p2 = int(header_m.group(1)), int(header_m.group(2)), int(header_m.group(3))
    elif marker_items and not marker_incomplete and not has_omitted:
        p0, p1, p2 = item_p0, item_p1, item_p2
    else:
        return _FAIL_CLOSED_FINDINGS
    p0, p1, p2 = max(p0, item_p0), max(p1, item_p1), max(p2, item_p2)
    if marker_incomplete or has_omitted:
        return (p0, p1, p2, (), (), ()) if (p0 or p1 or p2) else _FAIL_CLOSED_FINDINGS
    return _FAIL_CLOSED_FINDINGS if (p0 == 0 and p1 == 0 and p2 == 0) else (p0, p1, p2, fids, ffiles, findings)


_COMPARE_FILES_TRUNCATION_LIMIT = 300


def _gh_compare_heads(repo: str, prev_sha: str, curr_sha: str, *, gh_bin: str = "gh", runner: CommandRunner = _default_runner, timeout: float = 30.0) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None:
    """Return verified (changed, renamed) files for ahead/identical commits, or None on unverified/diverged/truncated compare."""
    slug, p_sha, c_sha = _check_repo(repo), _check_sha(prev_sha, name="prev_sha"), _check_sha(curr_sha, name="curr_sha")
    if (proc := runner([gh_bin, "api", f"repos/{slug}/compare/{p_sha}...{c_sha}"], None, timeout)).returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(data, Mapping) or str(data.get("status") or "") not in {"ahead", "identical"} or not isinstance(data.get("files"), list) or len(data["files"]) >= _COMPARE_FILES_TRUNCATION_LIMIT:
        return None
    changed, renamed = set(), set()
    for item in data["files"]:
        if isinstance(item, Mapping):
            fn, prev_fn = item.get("filename"), item.get("previous_filename")
            if isinstance(fn, str) and fn.strip():
                changed.add(fn.strip())
            if isinstance(prev_fn, str) and prev_fn.strip():
                changed.add(prev_fn.strip())
            if str(item.get("status") or "") == "renamed" and isinstance(prev_fn, str) and prev_fn.strip() and isinstance(fn, str) and fn.strip():
                renamed.add((prev_fn.strip(), fn.strip()))
    return tuple(sorted(changed)), tuple(sorted(renamed))


def _latest_by_key(items: Sequence[Mapping[str, Any]], key_fn: Callable[[Mapping[str, Any], int], str]) -> dict[str, Mapping[str, Any]]:
    latest: dict[str, tuple[tuple[int, int], Mapping[str, Any]]] = {}
    for idx, item in enumerate(items):
        if key := key_fn(item, idx):
            rid = _non_bool_int(item.get("id"))
            rank = (rid if rid is not None else idx, _non_bool_int(item.get("run_attempt")) or 0)
            if key not in latest or rank >= latest[key][0]:
                latest[key] = (rank, item)
    return {k: v[1] for k, v in latest.items()}


def _workflow_run_key(run: Mapping[str, Any], idx: int) -> str:
    raw_wf = run.get("workflow_id")
    wf = str(raw_wf) if raw_wf is not None and str(raw_wf).strip() else (_normalize_workflow_path(run.get("path")) or str(run.get("name") or "").strip().lower())
    event = str(run.get("event") or "").strip().lower()
    branch = str(run.get("head_branch") or "").strip()
    pr_nums = tuple(sorted({n for p in (run.get("pull_requests") or ()) if isinstance(p, Mapping) and (n := _non_bool_int(p.get("number"))) is not None}))
    if wf and event:
        return f"{wf}\0{event}\0{branch}\0{','.join(map(str, pr_nums))}"
    rid = _non_bool_int(run.get("id"))
    return f"run:{rid if rid is not None else idx}"


def _run_matches_pr(run: Mapping[str, Any], pr_num: int, *, expected_base_ref: str | None = None) -> bool:
    prs, want = run.get("pull_requests"), str(expected_base_ref or "").strip()
    return isinstance(prs, list) and any(
        isinstance(p, Mapping) and _non_bool_int(p.get("number")) == pr_num and (not want or (isinstance(p.get("base"), Mapping) and str(p["base"].get("ref") or "").strip() == want))
        for p in prs
    )


def _run_is_other_pr(run: Mapping[str, Any], pr_num: int) -> bool:
    if str(run.get("event") or "").strip().lower() != "pull_request":
        return False
    prs = [n for p in (run.get("pull_requests") or ()) if isinstance(p, Mapping) and (n := _non_bool_int(p.get("number"))) is not None]
    return bool(prs) and pr_num not in prs


def _check_run_app_identity(chk: Mapping[str, Any]) -> tuple[str, str]:
    app = chk.get("app") if isinstance(chk.get("app"), Mapping) else {}
    app_id, app_slug = _non_bool_int(app.get("id")), str(app.get("slug") or "").strip().lower()
    app_key = f"id:{app_id}" if app_id is not None else (f"slug:{app_slug}" if app_slug else f"run:{_non_bool_int(chk.get('id')) or ''}")
    return app_key, app_slug


def _check_run_key(chk: Mapping[str, Any], idx: int) -> str:
    rid = _non_bool_int(chk.get("id"))
    suite = chk.get("check_suite") if isinstance(chk.get("check_suite"), Mapping) else {}
    suite_id = _non_bool_int(suite.get("id"))
    name = str(chk.get("name") or "").strip().lower()
    if suite_id is not None and name:
        return f"{_check_run_app_identity(chk)[0]}\0suite:{suite_id}\0{name}"
    return f"run:{rid if rid is not None else idx}"


def _gh_fetch_all_commit_statuses(slug: str, target_sha: str, *, gh_bin: str, run_cmd: CommandRunner, timeout: float) -> list[Mapping[str, Any]] | None:
    all_statuses: list[Mapping[str, Any]] = []
    expected_total: int | None = None
    for page in range(1, 11):
        proc = run_cmd([gh_bin, "api", f"repos/{slug}/commits/{target_sha}/status?per_page=100&page={page}"], None, timeout)
        if proc.returncode != 0:
            return None
        try:
            data = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            return None
        if not isinstance(data, Mapping) or not isinstance(raw_list := data.get("statuses"), list):
            return None
        if (tc := _non_bool_int(data.get("total_count"))) is not None:
            expected_total = tc
        all_statuses.extend(st for st in raw_list if isinstance(st, Mapping))
        if len(raw_list) < 100 or (expected_total is not None and len(all_statuses) >= expected_total):
            break
        if page == 10:
            return None
    if expected_total is not None and len(all_statuses) < expected_total:
        return None
    return all_statuses


def _gh_resolve_workflow_path(
    slug: str,
    run: Mapping[str, Any],
    *,
    cache: dict[int, str | None],
    gh_bin: str,
    run_cmd: CommandRunner,
    timeout: float,
) -> str | None:
    """Resolve an Actions run's authoritative workflow path, querying the workflow endpoint when `.yml@*.yml` is ambiguous."""
    raw = run.get("path")
    if not _is_ambiguous_workflow_path(raw):
        return _normalize_workflow_path(raw)
    wf_id = _non_bool_int(run.get("workflow_id"))
    if wf_id is None or wf_id < 1:
        return None
    if wf_id in cache:
        return cache[wf_id]
    proc = run_cmd([gh_bin, "api", f"repos/{slug}/actions/workflows/{wf_id}"], None, timeout)
    if proc.returncode != 0:
        cache[wf_id] = None
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        cache[wf_id] = None
        return None
    wf_path = str(data.get("path") or "").strip() if isinstance(data, Mapping) else ""
    stripped_raw = _strip_slash_workflow_ref(raw)
    if not wf_path or _WORKFLOW_PATH_SLASH_REF_RE.match(wf_path) or (stripped_raw != wf_path and not stripped_raw.startswith(f"{wf_path}@")):
        cache[wf_id] = None
        return None
    cache[wf_id] = wf_path
    return wf_path


def _is_auxiliary_code_mower_workflow_filename(filename: str) -> bool:
    base = Path(str(filename or "")).name.lower()
    return base in _GATE_WORKFLOW_BASENAMES or base in _AUXILIARY_WORKFLOW_BASENAMES


def _is_non_ci_code_mower_workflow(run: Mapping[str, Any], expected_wfs: Collection[str], *, resolved_path: str | None = "") -> bool:
    if resolved_path is None:
        return False
    if resolved_path:
        raw_path = resolved_path
    else:
        if _is_ambiguous_workflow_path(run.get("path")):
            return False
        raw_path = _normalize_workflow_path(run.get("path"))
    raw_name = str(run.get("name") or "").strip().lower()
    if raw_path in expected_wfs or any(not w.startswith(".github/workflows/") and w.lower() in {raw_name, raw_path.lower()} for w in expected_wfs):
        return False
    return _is_auxiliary_code_mower_workflow_filename(raw_path)


def _workflow_matches_any(wf: str, runs: Sequence[Mapping[str, Any]]) -> bool:
    return any(str(r.get("_resolved_path") or "") == wf for r in runs) if wf.startswith(".github/workflows/") else any(wf.lower() in {str(r.get("name") or "").strip().lower(), str(r.get("_resolved_path") or "").lower()} for r in runs)


def _parse_gate_on_block(text: str) -> Any:
    try:
        import yaml
        return yaml.safe_load(text)
    except ImportError:
        lines, in_on = [], False
        for raw in text.splitlines():
            if not in_on and raw.startswith(("on:", '"on":', "'on':")):
                in_on, lines = True, ["on:" + raw.split(":", 1)[1]]
            elif in_on and (s := raw.strip()) and not s.startswith("#") and not raw[0].isspace():
                break
            elif in_on:
                lines.append(raw)
        return yaml_subset._YamlSubsetParser("\n".join(lines)).parse() if lines else {}


def _watched_workflows_from_active_gate(repo_slug: str = "", *, gh_bin: str = "gh", run_cmd: CommandRunner | None = None, timeout: float = 30.0) -> tuple[str, ...] | None:
    if not (wf_ref := os.environ.get("GITHUB_WORKFLOW_REF", "").strip()):
        return None
    wf_path, wf_sha = _normalize_workflow_path(wf_ref), os.environ.get("GITHUB_WORKFLOW_SHA", "").strip().lower()
    rel = wf_path[wf_path.find(".github/workflows/") :] if ".github/workflows/" in wf_path else ""
    if not rel or ".." in Path(rel).parts or (repo_slug and not wf_path.lower().startswith(f"{repo_slug.lower()}/")) or not _FULL_SHA_RE.fullmatch(wf_sha):
        return ()
    text: str | None = None
    for root in [*(Path(p).parent for p in (os.environ.get("CALLER_CONFIG_PATH", "").strip(),) if p), *(Path(w) for w in (os.environ.get("GITHUB_WORKSPACE", "").strip(),) if w)]:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            if (gp := subprocess.run(["git", "-C", str(root), "show", f"{wf_sha}:{rel}"], capture_output=True, text=True, timeout=min(timeout, 10.0), check=False)).returncode == 0 and gp.stdout:
                text = gp.stdout
                break
    if text is None and run_cmd is not None and repo_slug:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            cp = run_cmd([gh_bin, "api", f"repos/{repo_slug}/contents/{rel}?ref={wf_sha}"], None, timeout)
            if cp.returncode == 0 and isinstance(cd := _json_or_none(cp.stdout), Mapping) and cd.get("type") == "file" and cd.get("encoding") == "base64" and isinstance(cd.get("content"), str):
                with contextlib.suppress(Exception):
                    text = base64.b64decode(cd["content"]).decode("utf-8")
    try:
        data = _parse_gate_on_block(text) if text else None
        on_blk = (data.get("on") or data.get(True)) if isinstance(data, Mapping) else None
        wf_run = on_blk.get("workflow_run") if isinstance(on_blk, Mapping) else None
        types = wf_run.get("types") if isinstance(wf_run, Mapping) else None
        if not isinstance(wf_run, Mapping) or wf_run.get("branches") is not None or wf_run.get("branches-ignore") is not None or (types is not None and "completed" not in [str(t).strip().lower() for t in (types if isinstance(types, list) else [types])]):
            return ()
        raw_wfs = wf_run.get("workflows")
        return tuple(w for w in (_normalize_ci_workflows([raw_wfs] if isinstance(raw_wfs, str) else raw_wfs) if isinstance(raw_wfs, (list, str)) else ()) if not w.startswith(".github/workflows/"))
    except Exception:
        return ()


def _gh_check_ci_state(repo: str, sha: str, *, pr_number: int | None = None, gate_context: str = "code-mower/gate", shadow_gate_context: str | None = _GATE_SHADOW_CONTEXT, ci_workflows: Sequence[str] | None = None, watched_ci_workflows: Sequence[str] | None = None, expected_base_ref: str | None = None, conditional_ci_workflows: Sequence[Mapping[str, Any]] | None = None, pr_changed_files: Sequence[str] | None = None, base_sha: str | None = None, gh_bin: str = "gh", runner: CommandRunner | None = None, timeout: float = 30.0) -> str:
    """Return 'passed', 'pending', or 'failed' for CI checks/runs/statuses on a PR commit."""
    slug, target_sha = _check_repo(repo), _check_sha(sha)
    if pr_number is None:
        return "failed"
    expected_wfs: tuple[str, ...] | None = None
    watched_wfs: tuple[str, ...] | None = None
    norm_cond: tuple[dict[str, Any], ...] = ()
    try:
        if ci_workflows is not None:
            expected_wfs = _normalize_ci_workflows(ci_workflows)
        if watched_ci_workflows is not None:
            watched_wfs = _normalize_ci_workflows(watched_ci_workflows)
        if conditional_ci_workflows is not None:
            norm_cond = _normalize_conditional_ci_workflows(conditional_ci_workflows)
    except ValueError:
        return "failed"
    target_pr = _check_int(pr_number, "pr_number", min_value=1)
    gh_token = os.environ.get("GITHUB_TOKEN") or None
    checks_token = os.environ.get("CODE_MOWER_CHECKS_READ_TOKEN") or gh_token
    run_cmd = runner if runner is not None else _runner_with_token(gh_token)
    checks_cmd = runner if runner is not None else _runner_with_token(checks_token)
    if norm_cond:
        resolved_files = pr_changed_files
        if resolved_files is None and _conditional_workflows_need_files(norm_cond, base_ref=expected_base_ref):
            resolved_files = _gh_list_pr_files(slug, target_pr, head_sha=target_sha, base_sha=base_sha, gh_bin=gh_bin, runner=run_cmd, timeout=timeout)
        matched_cond = _matching_conditional_ci_workflows(norm_cond, base_ref=expected_base_ref, changed_files=resolved_files)
        if matched_cond is None:
            return "failed"
        if matched_cond:
            expected_wfs = tuple(dict.fromkeys((*(expected_wfs or ()), *matched_cond)))
    runs_p = run_cmd([gh_bin, "api", f"repos/{slug}/actions/runs?head_sha={target_sha}&per_page=100"], None, timeout)
    checks_p = checks_cmd([gh_bin, "api", f"repos/{slug}/commits/{target_sha}/check-runs?per_page=100"], None, timeout)
    statuses = _gh_fetch_all_commit_statuses(slug, target_sha, gh_bin=gh_bin, run_cmd=run_cmd, timeout=timeout)
    if runs_p.returncode != 0 or checks_p.returncode != 0 or statuses is None:
        return "failed"
    try:
        runs_d, checks_d = json.loads(runs_p.stdout or "{}"), json.loads(checks_p.stdout or "{}")
    except json.JSONDecodeError:
        return "failed"
    if not isinstance(runs_d, Mapping) or not isinstance(runs_d.get("workflow_runs"), list) or not isinstance(checks_d, Mapping) or not isinstance(checks_d.get("check_runs"), list):
        return "failed"
    if ((rc := _non_bool_int(runs_d.get("total_count"))) is not None and rc > len(runs_d["workflow_runs"])) or ((cc := _non_bool_int(checks_d.get("total_count"))) is not None and cc > len(checks_d["check_runs"])):
        return "failed"
    wf_path_cache: dict[int, str | None] = {}
    resolved_run_paths: dict[int, str | None] = {}
    other_pr_suites, aux_suites, keep_suites = set(), set(), set()
    for idx, r in enumerate(runs_d["workflow_runs"]):
        if not isinstance(r, Mapping):
            continue
        if _run_is_other_pr(r, target_pr):
            if (sid := _non_bool_int(r.get("check_suite_id"))) is not None:
                other_pr_suites.add(sid)
            continue
        rpath = _gh_resolve_workflow_path(slug, r, cache=wf_path_cache, gh_bin=gh_bin, run_cmd=run_cmd, timeout=timeout)
        if rpath is None:
            return "failed"
        resolved_run_paths[idx] = rpath
        if (sid := _non_bool_int(r.get("check_suite_id"))) is not None:
            if _is_non_ci_code_mower_workflow(r, expected_wfs or (), resolved_path=rpath):
                aux_suites.add(sid)
            else:
                keep_suites.add(sid)
    excluded_other_pr_suites, excluded_aux_suites = other_pr_suites - keep_suites, aux_suites - keep_suites
    non_gate_runs = [
        {**r, "_resolved_path": resolved_run_paths[idx]}
        for idx, r in enumerate(runs_d["workflow_runs"])
        if isinstance(r, Mapping)
        and not _run_is_other_pr(r, target_pr)
        and not _is_non_ci_code_mower_workflow(r, expected_wfs or (), resolved_path=resolved_run_paths[idx])
    ]
    latest_runs = _latest_by_key(non_gate_runs, _workflow_run_key)
    has_actions_pending = has_external_pending = False
    for r in latest_runs.values():
        r_status, r_conc = str(r.get("status") or "").lower(), str(r.get("conclusion") or "").lower()
        if (r_status == "completed" and r_conc not in _CI_OK_CONCLUSIONS) or (r_status != "completed" and r_status not in _CI_PENDING_STATUSES):
            return "failed"
        has_actions_pending = has_actions_pending or (r_status != "completed")
    excluded_contexts = {ctx.strip().lower() for ctx in (gate_context, _GATE_SHADOW_CONTEXT, shadow_gate_context or "") if isinstance(ctx, str) and ctx.strip()}
    for st in statuses:
        if str(st.get("context") or "").strip().lower() in excluded_contexts:
            continue
        if (st_state := str(st.get("state") or "").lower()) == "pending":
            has_external_pending = True
        elif st_state != "success":
            return "failed"
    ignored = _GATE_CHECK_NAMES | excluded_contexts
    non_gate_chks = [
        c for c in checks_d["check_runs"]
        if isinstance(c, Mapping)
        and not (str(c.get("name") or "").strip().lower() in ignored and _check_run_app_identity(c)[1] == "github-actions")
        and not (isinstance(cs := c.get("check_suite"), Mapping) and (
            _non_bool_int(cs.get("id")) in excluded_other_pr_suites
            or (_non_bool_int(cs.get("id")) in excluded_aux_suites and _check_run_app_identity(c)[1] == "github-actions")
        ))
    ]
    latest_chks = _latest_by_key(non_gate_chks, _check_run_key)
    for c in latest_chks.values():
        c_status, c_conc = str(c.get("status") or "").lower(), str(c.get("conclusion") or "").lower()
        if (c_status == "completed" and c_conc not in _CI_OK_CONCLUSIONS) or (c_status != "completed" and c_status not in _CI_PENDING_STATUSES):
            return "failed"
        if c_status != "completed":
            if _check_run_app_identity(c)[1] == "github-actions":
                has_actions_pending = True
            else:
                has_external_pending = True
    if expected_wfs == ():
        return "passed" if (not has_actions_pending and not has_external_pending) else "failed"
    success_actions_suites = {
        sid for c in latest_chks.values()
        if str(c.get("conclusion") or "").lower() == "success"
        and _check_run_app_identity(c)[1] == "github-actions"
        and isinstance(cs := c.get("check_suite"), Mapping)
        and (sid := _non_bool_int(cs.get("id"))) is not None
    }
    pr_latest = _latest_by_key([r for r in non_gate_runs if str(r.get("event") or "").strip().lower() == "pull_request" and _run_matches_pr(r, target_pr, expected_base_ref=expected_base_ref)], _workflow_run_key)
    pr_ok_runs = [
        r for r in pr_latest.values()
        if str(r.get("status") or "").lower() == "completed"
        and str(r.get("conclusion") or "").lower() == "success"
        and (sid := _non_bool_int(r.get("check_suite_id"))) is not None
        and sid in success_actions_suites
    ]
    pr_pending_runs = [r for r in pr_latest.values() if str(r.get("status") or "").lower() in _CI_ACTIVE_PENDING_STATUSES]
    pr_pending_ids, pr_pending_suites = {id(r) for r in pr_pending_runs}, {sid for r in pr_pending_runs if (sid := _non_bool_int(r.get("check_suite_id"))) is not None}
    other_pending = has_external_pending or any(str(r.get("status") or "").lower() in _CI_PENDING_STATUSES and id(r) not in pr_pending_ids for r in latest_runs.values()) or any(str(c.get("status") or "").lower() in _CI_PENDING_STATUSES and not (str(c.get("status") or "").lower() in _CI_ACTIVE_PENDING_STATUSES and _check_run_app_identity(c)[1] == "github-actions" and isinstance(cs := c.get("check_suite"), Mapping) and _non_bool_int(cs.get("id")) in pr_pending_suites) for c in latest_chks.values())
    if watched_ci_workflows is None and pr_pending_runs and not other_pending:
        active_watched = _watched_workflows_from_active_gate(slug, gh_bin=gh_bin, run_cmd=run_cmd, timeout=timeout)
        watched_wfs = active_watched if active_watched is not None else expected_wfs
    all_pending_watched = bool(watched_wfs) and bool(pr_pending_runs) and all(any(_workflow_matches_any(wf, (r,)) for wf in watched_wfs) for r in pr_pending_runs)
    if expected_wfs is None:
        return ("passed" if pr_ok_runs else "failed") if (not has_actions_pending and not has_external_pending) else ("pending" if (not other_pending and all_pending_watched) else "failed")
    if not has_actions_pending and not has_external_pending and all(_workflow_matches_any(wf, pr_ok_runs) for wf in expected_wfs):
        return "passed"
    return "pending" if (not other_pending and all_pending_watched and all(_workflow_matches_any(wf, (*pr_ok_runs, *pr_pending_runs)) for wf in expected_wfs)) else "failed"


def _gh_check_ci_passed(repo: str, sha: str, *, pr_number: int | None = None, gate_context: str = "code-mower/gate", shadow_gate_context: str | None = _GATE_SHADOW_CONTEXT, ci_workflows: Sequence[str] | None = None, watched_ci_workflows: Sequence[str] | None = None, expected_base_ref: str | None = None, conditional_ci_workflows: Sequence[Mapping[str, Any]] | None = None, pr_changed_files: Sequence[str] | None = None, base_sha: str | None = None, gh_bin: str = "gh", runner: CommandRunner | None = None, timeout: float = 30.0) -> bool:
    return _gh_check_ci_state(repo, sha, pr_number=pr_number, gate_context=gate_context, shadow_gate_context=shadow_gate_context, ci_workflows=ci_workflows, watched_ci_workflows=watched_ci_workflows, expected_base_ref=expected_base_ref, conditional_ci_workflows=conditional_ci_workflows, pr_changed_files=pr_changed_files, base_sha=base_sha, gh_bin=gh_bin, runner=runner, timeout=timeout) == "passed"


def _resolve_posting_actor_login(*, app_token_active: bool = False, app_slug: str | None = None, gh_bin: str = "gh", runner: CommandRunner = _default_runner, timeout: float = 30.0) -> str | None:
    """Resolve verified bot login for the active gate token; default to github-actions[bot] only when Actions posts."""
    if not app_token_active:
        return "github-actions[bot]"
    raw_slug = app_slug if app_slug is not None else os.environ.get("CODE_MOWER_GATE_APP_SLUG", "")
    if isinstance(raw_slug, str) and (slug := raw_slug.strip()):
        if slug.lower().endswith("[bot]"):
            slug = slug[:-5]
        return f"{slug}[bot]" if _SAFE_APP_SLUG_RE.fullmatch(slug) else None
    proc = runner([gh_bin, "api", "graphql", "-f", "query={ viewer { __typename login } }"], None, timeout)
    if proc.returncode != 0:
        return None
    try:
        viewer = (json.loads(proc.stdout or "{}").get("data") or {}).get("viewer")
    except (json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(viewer, Mapping) or not isinstance(login := viewer.get("login"), str) or not login.strip():
        return None
    norm = login.strip()
    return f"{norm}[bot]" if viewer.get("__typename") == "Bot" and not norm.lower().endswith("[bot]") else norm


_PR_FILES_TRUNCATION_LIMIT = 3000
_CHECKIN_SHA_RE = re.compile(re.escape(P2_OWNER_CHECKIN_MARKER_PREFIX) + r" head_sha=([0-9a-f]{40}) -->")
_CHECKIN_SCOPE_RE = re.compile(re.escape(P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX) + r" head_sha=([0-9a-f]{40}) bc=([0-9]+) scope=[0-9a-f]{16} -->")


def _json_or_none(raw: str | None) -> Any:
    try:
        return json.loads(raw or "")
    except json.JSONDecodeError:
        return None

def _valid_file_path(val: object) -> bool:
    return isinstance(val, str) and bool(val.strip()) and not any(ord(c) < 32 or ord(c) == 127 for c in val)


def _extract_file_paths(items: Sequence[Any]) -> tuple[str, ...] | None:
    paths: set[str] = set()
    for it in items:
        if not isinstance(it, Mapping) or not _valid_file_path(fn := it.get("filename")):
            return None
        paths.add(fn)
        is_renamed = str(it.get("status") or "").strip().lower() == "renamed"
        if is_renamed or ("previous_filename" in it and it["previous_filename"] is not None):
            if not _valid_file_path(prev := it.get("previous_filename")):
                return None
            paths.add(prev)
    return tuple(sorted(paths))

def _gh_fetch_pr_refs(repo: str, pr_number: int, *, gh_bin: str = "gh", runner: CommandRunner | None = None, timeout: float = 30.0) -> tuple[str, str, str] | None:
    slug, num, run_cmd = _check_repo(repo), _check_int(pr_number, "pr_number", min_value=1), (runner if runner is not None else _runner_with_token(os.environ.get("GITHUB_TOKEN") or None))
    if (hp := run_cmd([gh_bin, "api", f"repos/{slug}/pulls/{num}"], None, timeout)).returncode != 0 or not isinstance(hd := _json_or_none(hp.stdout), Mapping):
        return None
    h_sha, b_sha, b_ref = str(((hd.get("head") or {}).get("sha")) or "").strip().lower(), str(((hd.get("base") or {}).get("sha")) or "").strip().lower(), str(((hd.get("base") or {}).get("ref")) or "").strip()
    return (h_sha, b_sha, b_ref) if _FULL_SHA_RE.fullmatch(h_sha) and _FULL_SHA_RE.fullmatch(b_sha) else None

def _gh_list_pr_files_with_merge_base(repo: str, pr_number: int, *, head_sha: str | None = None, base_sha: str | None = None, gh_bin: str = "gh", runner: CommandRunner | None = None, timeout: float = 30.0) -> tuple[tuple[str, ...], str] | None:
    slug, num, target_sha, b_sha = _check_repo(repo), _check_int(pr_number, "pr_number", min_value=1), (_check_sha(head_sha) if head_sha else None), (_check_sha(base_sha, name="base_sha") if base_sha else None)
    run_cmd = runner if runner is not None else _runner_with_token(os.environ.get("GITHUB_TOKEN") or None)
    def _compare(cmp_base: str) -> tuple[str, list[Any] | None]:
        if (cmp_p := run_cmd([gh_bin, "api", f"repos/{slug}/compare/{cmp_base}...{target_sha}"], None, timeout)).returncode != 0 or not isinstance(cmp_d := _json_or_none(cmp_p.stdout), Mapping):
            return "", None
        raw_mb = str(((cmp_d.get("merge_base_commit") or {}).get("sha")) or "").strip().lower() if isinstance(cmp_d.get("merge_base_commit"), Mapping) else ""
        return (raw_mb if _FULL_SHA_RE.fullmatch(raw_mb) else ""), (cmp_d["files"] if isinstance(cmp_d.get("files"), list) else None)
    merge_base_sha = ""
    if b_sha and target_sha:
        merge_base_sha, cmp_files = _compare(b_sha)
        if cmp_files is not None and merge_base_sha and len(cmp_files) < _COMPARE_FILES_TRUNCATION_LIMIT:
            return None if (extracted := _extract_file_paths(cmp_files)) is None else (extracted, merge_base_sha)
    pre_refs = _gh_fetch_pr_refs(slug, num, gh_bin=gh_bin, runner=run_cmd, timeout=timeout) if target_sha else None
    if (target_sha and (pre_refs is None or pre_refs[0] != target_sha or (b_sha and pre_refs[1] != b_sha))) or (proc := run_cmd([gh_bin, "api", "--paginate", "--slurp", f"repos/{slug}/pulls/{num}/files?per_page=100"], None, timeout)).returncode != 0 or not isinstance(raw := _json_or_none(proc.stdout), list):
        return None
    items = [e for page in raw for e in (page if isinstance(page, list) else [page])]
    if len(items) >= _PR_FILES_TRUNCATION_LIMIT or (target_sha and ((post_refs := _gh_fetch_pr_refs(slug, num, gh_bin=gh_bin, runner=run_cmd, timeout=timeout)) is None or post_refs != pre_refs)) or (extracted := _extract_file_paths(items)) is None:  # type: ignore[index]
        return None
    if not merge_base_sha and target_sha and pre_refs and pre_refs[1] and pre_refs[1] != b_sha:
        merge_base_sha = _compare(pre_refs[1])[0]
    return None if (target_sha and not merge_base_sha) else (extracted, merge_base_sha)


def _gh_list_pr_files(repo: str, pr_number: int, *, head_sha: str | None = None, base_sha: str | None = None, gh_bin: str = "gh", runner: CommandRunner | None = None, timeout: float = 30.0) -> tuple[str, ...] | None:
    res = _gh_list_pr_files_with_merge_base(repo, pr_number, head_sha=head_sha, base_sha=base_sha, gh_bin=gh_bin, runner=runner, timeout=timeout)
    return res[0] if res is not None else None


def _checkin_scope_token(*, head_sha: str, base_ref: str | None, protected_paths: Sequence[str], base_change_count: int = 0, merge_base_sha: str = "") -> str:
    data: dict[str, Any] = {"base_changes": base_change_count, "base_ref": (base_ref or "").strip(), "head_sha": head_sha, "protected_paths": sorted(protected_paths)}
    if mb := merge_base_sha.strip().lower():
        data["merge_base_sha"] = mb
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


def _comment_matches_checkin(body: str, *, head_sha: str, checkin_scope: str | None = None) -> bool:
    if f"{P2_OWNER_CHECKIN_MARKER_PREFIX} head_sha={head_sha} -->" not in body:
        return False
    return True if not checkin_scope else (f"{P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX} head_sha={head_sha} {checkin_scope} -->" in body or f"{P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX} head_sha={head_sha} scope={checkin_scope.split(' scope=', 1)[-1]} -->" in body)


_BASE_CHANGE_EVENTS = frozenset({"base_ref_changed", "automatic_base_change_succeeded", "base_ref_force_pushed"})


def _base_change_info(events: Sequence[Mapping[str, Any]] | None) -> tuple[bool, float | None, int]:
    if not events:
        return False, None, 0
    max_ts: float | None = None
    seen: set[tuple[str, float, int | None]] = set()
    for ev in events:
        if isinstance(ev, Mapping) and (en := str(ev.get("event") or "")) in _BASE_CHANGE_EVENTS:
            ts = _parse_timestamp(str(ev.get("created_at") or ev.get("createdAt") or ""))
            if ts[0] != 1:
                return True, None, len(seen)
            seen.add((en, ts[1], _non_bool_int(ev.get("id"))))
            max_ts = ts[1] if max_ts is None else max(max_ts, ts[1])
    return False, max_ts, len(seen)


def _checkin_ts_after_floor(body: str, ts_val: float, floor_ts: float | None) -> bool:
    if floor_ts is None:
        return True
    # Scoped comments encode base_change_count so same-second fresh check-ins deduplicate; legacy unscoped comments require strictly later timestamp.
    return ts_val >= floor_ts if P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX in body else ts_val > floor_ts


def is_bot_p2_checkin_hold(comments: Sequence[Mapping[str, Any]], events: Sequence[Mapping[str, Any]], *, head_sha: str, needs_owner_label: str, owner_decision_label: str, labels: Collection[str], trusted_authors: Collection[str]) -> tuple[bool, bool]:
    if not needs_owner_label or needs_owner_label not in labels or not owner_decision_label or owner_decision_label not in labels or not (trusted_set := _normalize_trusted_authors(trusted_authors)) or not _FULL_SHA_RE.fullmatch(target_sha := head_sha.strip().lower()):
        return False, False
    lbl_evs = [(str(ev.get("event") or ""), _parse_timestamp(str(ev.get("created_at") or ev.get("createdAt") or "")), str(((ev.get("actor") or {}).get("login")) or "").strip().lower()) for ev in events if isinstance(ev, Mapping) and str(((ev.get("label") or {}).get("name")) or "") == needs_owner_label]
    last_lbl_actor, last_lbl_ts = next(((act, ts) for en, ts, act in reversed(lbl_evs) if en == "labeled"), ("", (0, 0.0)))
    last_unlbl_ts = max((ts for en, ts, _ in lbl_evs if en == "unlabeled" and ts[0] == 1), default=(0, 0.0))
    checkins: list[tuple[float, str, int | None]] = []
    for c in comments:
        if not isinstance(c, Mapping) or str(((c.get("user") or {}).get("login")) or "").strip().lower() not in trusted_set or (ts := _parse_timestamp(str(c.get("created_at") or c.get("createdAt") or "")))[0] != 1:
            continue
        body = str(c.get("body") or "")
        scoped_bcs = {m.group(1): int(m.group(2)) for m in _CHECKIN_SCOPE_RE.finditer(body)}
        checkins.extend((ts[1], sha, scoped_bcs.get(sha)) for sha in _CHECKIN_SHA_RE.findall(body))
    if last_lbl_actor not in trusted_set or last_lbl_ts[0] != 1 or not checkins or not any((last_unlbl_ts[0] != 1 or ts > last_unlbl_ts[1]) and last_lbl_ts[1] >= ts for ts, _, _ in checkins):
        return False, False
    latest_ts, latest_sha, latest_bc = max(checkins, key=lambda x: (x[0], x[2] if x[2] is not None else -1))
    bad_bc, bc_ts, bc_count = _base_change_info(events)
    return True, (latest_sha == target_sha and not bad_bc and (bc_ts is None or (latest_bc is not None and latest_ts >= bc_ts and latest_bc == bc_count) or (latest_bc is None and latest_ts > bc_ts)))

def _gh_list_issue_events(repo: str, pr_number: int, *, gh_bin: str = "gh", runner: CommandRunner | None = None, timeout: float = 30.0) -> list[Mapping[str, Any]] | None:
    slug, num, run_cmd = _check_repo(repo), _check_int(pr_number, "pr_number", min_value=1), (runner if runner is not None else _runner_with_token(os.environ.get("GITHUB_TOKEN") or None))
    return None if (p := run_cmd([gh_bin, "api", "--paginate", "--slurp", f"repos/{slug}/issues/{num}/timeline?per_page=100"], None, timeout)).returncode != 0 or not isinstance(raw := _json_or_none(p.stdout), list) else [e for pg in raw for e in (pg if isinstance(pg, list) else [pg]) if isinstance(e, Mapping)]

def _unapplied_checkin_labels(missing: Sequence[str], *, comments: Sequence[Mapping[str, Any] | FollowupIssueComment | str], events: Sequence[Mapping[str, Any]] | None, head_sha: str, trusted_authors: Collection[str], list_fn: Callable[[str, int], Sequence[Mapping[str, Any] | FollowupIssueComment | str]] | None = None, fetch_live_events: bool = False, repo_slug: str = "", pr_num: int = 0, checkin_scope: str | None = None, min_created_at: float | None = None) -> list[str]:
    if not missing or not (tset := _normalize_trusted_authors(trusted_authors)):
        return []
    def _ts_from(items: Sequence[Mapping[str, Any] | FollowupIssueComment | str], floor_ts: float | None) -> list[float]:
        return [
            ts[1]
            for c in items
            for author, body, raw_ts in [((c.author.strip().lower(), c.body, c.created_at) if isinstance(c, FollowupIssueComment) else (str(((c.get("user") or {}).get("login")) or "").strip().lower(), str(c.get("body") or ""), str(c.get("created_at") or c.get("createdAt") or "")) if isinstance(c, Mapping) else ("", "", ""))]
            if author in tset and _comment_matches_checkin(body, head_sha=head_sha, checkin_scope=checkin_scope) and (ts := _parse_timestamp(raw_ts))[0] == 1 and _checkin_ts_after_floor(body, ts[1], floor_ts)
        ]
    c_ts, eff_events = _ts_from(comments, min_created_at), events
    if not c_ts and list_fn is not None:
        live_comments = list_fn(repo_slug, pr_num)
        live_floor = min_created_at
        if fetch_live_events:
            live_ev = _gh_list_issue_events(repo_slug, pr_num)
            eff_events = live_ev
            bad_live_bc, live_bc_ts, _ = _base_change_info(eff_events)
            if bad_live_bc:
                return []
            if live_bc_ts is not None:
                live_floor = live_bc_ts if live_floor is None else max(live_floor, live_bc_ts)
        c_ts = _ts_from(live_comments, live_floor)
    if not c_ts or eff_events is None:
        return []
    last_bc_idx = max((i for i, ev in enumerate(eff_events) if isinstance(ev, Mapping) and str(ev.get("event") or "") in _BASE_CHANGE_EVENTS), default=-1)
    return [lbl for lbl in missing if not any(isinstance(ev, Mapping) and str(ev.get("event") or "") in {"labeled", "unlabeled"} and str(((ev.get("label") or {}).get("name")) or "") == lbl and ((ets := _parse_timestamp(str(ev.get("created_at") or ev.get("createdAt") or "")))[0] != 1 or ets[1] >= min(c_ts)) for ev in eff_events[last_bc_idx + 1 :])]


def _gh_post_pr_comment(repo: str, pr_number: int, body: str, *, gh_bin: str = "gh", runner: CommandRunner = _default_runner, timeout: float = 30.0) -> int | None:
    slug, num = _check_repo(repo), _check_int(pr_number, "pr_number", min_value=1)
    if (p := runner([gh_bin, "api", "-X", "POST", f"repos/{slug}/issues/{num}/comments", "--input", "-"], json.dumps({"body": body}), timeout)).returncode != 0:
        raise RuntimeError(f"gh api pr comment failed (exit {p.returncode})")
    cid = data.get("id") if isinstance(data := _json_or_none(p.stdout or "{}"), Mapping) else None
    return cid if isinstance(cid, int) and not isinstance(cid, bool) and cid >= 1 else None


def _gh_add_pr_labels(repo: str, pr_number: int, labels: Sequence[str], *, gh_bin: str = "gh", runner: CommandRunner = _default_runner, timeout: float = 30.0) -> None:
    slug, num, lbls = _check_repo(repo), _check_int(pr_number, "pr_number", min_value=1), [_check_owner_label(lbl) for lbl in labels]
    if lbls and (p := runner([gh_bin, "api", "-X", "POST", f"repos/{slug}/issues/{num}/labels", "--input", "-"], json.dumps({"labels": lbls}), timeout)).returncode != 0:
        raise RuntimeError(f"gh api pr label failed (exit {p.returncode})")


def _gh_add_pr_label(repo: str, pr_number: int, label: str, *, gh_bin: str = "gh", runner: CommandRunner = _default_runner, timeout: float = 30.0) -> None:
    _gh_add_pr_labels(repo, pr_number, (label,), gh_bin=gh_bin, runner=runner, timeout=timeout)


def _matching_pr_comments(comments: Sequence[Mapping[str, Any] | FollowupIssueComment | str], *, head_sha: str, marker_prefix: str, trusted_authors: Collection[str], followup_issue_ref: str | None = None, checkin_scope: str | None = None, min_created_at: float | None = None) -> list[int | None]:
    if not (trusted_set := _normalize_trusted_authors(trusted_authors)):
        return []
    entries = [((c.author.strip().lower(), c.body, c.comment_id, c.created_at) if isinstance(c, FollowupIssueComment) else (str(((c.get("user") or {}).get("login")) or "").strip().lower(), str(c.get("body") or ""), raw_cid if (raw_cid := _non_bool_int(c.get("id"))) is not None and raw_cid >= 1 else None, str(c.get("created_at") or c.get("createdAt") or ""))) for c in comments if isinstance(c, (FollowupIssueComment, Mapping))]
    out: list[int | None] = []
    for author, body, cid, raw_ts in entries:
        if author not in trusted_set or marker_prefix not in body:
            continue
        if min_created_at is not None and ((ts := _parse_timestamp(raw_ts))[0] != 1 or not _checkin_ts_after_floor(body, ts[1], min_created_at)):
            continue
        if marker_prefix == P2_CAP_GRADUATION_MARKER_PREFIX:
            pl = _json_or_none(body.split(marker_prefix, 1)[1].split(" -->", 1)[0].strip())
            if isinstance(pl, Mapping) and pl.get("head_sha") == head_sha and (followup_issue_ref is None or pl.get("followup_issue") == followup_issue_ref):
                out.append(cid)
        elif marker_prefix == P2_OWNER_CHECKIN_MARKER_PREFIX:
            if _comment_matches_checkin(body, head_sha=head_sha, checkin_scope=checkin_scope):
                out.append(cid)
        elif f"{marker_prefix} head_sha={head_sha} -->" in body:
            out.append(cid)
    return out

def _pr_comment_already_posted(comments: Sequence[Mapping[str, Any] | FollowupIssueComment | str], *, head_sha: str, marker_prefix: str, trusted_authors: Collection[str], followup_issue_ref: str | None = None, checkin_scope: str | None = None, min_created_at: float | None = None) -> bool:
    return bool(_matching_pr_comments(comments, head_sha=head_sha, marker_prefix=marker_prefix, trusted_authors=trusted_authors, followup_issue_ref=followup_issue_ref, checkin_scope=checkin_scope, min_created_at=min_created_at))

def _post_pr_comment_idempotent(*, repo_slug: str, pr_num: int, body: str, comments: Sequence[Mapping[str, Any]], head_sha: str, marker_prefix: str, trusted_authors: Collection[str], post_fn: Callable[[str, int, str], int | None], list_fn: Callable[[str, int], Sequence[Mapping[str, Any] | FollowupIssueComment | str]] | None = None, delete_fn: Callable[[str, int], None] | None = None, followup_issue_ref: str | None = None, checkin_scope: str | None = None, min_created_at: float | None = None) -> tuple[bool, int | None]:
    kw = {"head_sha": head_sha, "marker_prefix": marker_prefix, "trusted_authors": trusted_authors, "followup_issue_ref": followup_issue_ref, "checkin_scope": checkin_scope, "min_created_at": min_created_at}
    if _pr_comment_already_posted(comments, **kw) or (list_fn is not None and _pr_comment_already_posted(list_fn(repo_slug, pr_num), **kw)):
        return False, None
    posted_id = post_fn(repo_slug, pr_num, body)
    valid_id = posted_id if isinstance(posted_id, int) and not isinstance(posted_id, bool) and posted_id >= 1 else None
    if valid_id is not None and list_fn is not None and delete_fn is not None:
        with contextlib.suppress(Exception):
            winner_ids = [cid for cid in _matching_pr_comments(list_fn(repo_slug, pr_num), **kw) if isinstance(cid, int) and cid >= 1]
            if winner_ids and min(winner_ids) < valid_id:
                delete_fn(repo_slug, valid_id)
                return False, None
    return True, valid_id


def _normalize_ci_result(raw: object) -> str:
    if isinstance(raw, bool):
        return "passed" if raw else "failed"
    if isinstance(raw, str) and raw in {"passed", "pending", "failed"}:
        return raw
    return "failed"


def evaluate_and_graduate_from_gate(
    *, repo: str, pr_number: int, head_sha: str, lanes: Sequence[Mapping[str, Any]], required_lanes: Sequence[Mapping[str, Any]],
    comments: Sequence[Mapping[str, Any]], labels: Collection[str], trusted_comment_author: Callable[[Mapping[str, Any], str, str, object, str | None], bool],
    p2_cap_json: str | Mapping[str, Any] | None, decision_authorities: Sequence[str] = (), current_verdict_comment_ids: Mapping[str, int] | None = None,
    gate_context: str = "code-mower/gate", shadow_gate_context: str | None = _GATE_SHADOW_CONTEXT, io: P2GraduationIO | None = None,
    compare_heads: Callable[[str, str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None] | None = None,
    check_ci_passed: Callable[[str, str], bool | str] | None = None, post_pr_comment: Callable[[str, int, str], int | None] | None = None,
    add_pr_label: Callable[[str, int, str], None] | None = None, followup_trusted_authors: Collection[str] | None = None,
    posting_actor_login: str | None = None, app_token_active: bool | None = None, lock_path: str | Path | None = None,
    needs_owner_label: str | None = None, gate_override_label: str | None = None, pr_changed_files: Sequence[str] | None = None,
    fetch_pr_files: Callable[[str, int], Sequence[str] | None] | None = None, list_pr_comments: Callable[[str, int], Sequence[Mapping[str, Any] | FollowupIssueComment | str]] | None = None,
    delete_pr_comment: Callable[[str, int], None] | None = None, pr_base_sha: str | None = None, pr_base_ref: str | None = None, events: Sequence[Mapping[str, Any]] | None = None,
    fetch_pr_refs: Callable[[str, int], tuple[str, str, str] | None] | None = None, watched_ci_workflows: Sequence[str] | None = None,
) -> P2GateDecision | None:
    """Evaluate P2-cap eligibility from live gate state and execute graduation fail-closed."""
    if (parsed := parse_p2_cap_json(p2_cap_json)) is None or parsed[0].p2_round_limit is None:
        return None
    cfg, owner_decision_label, ci_workflows = parsed
    try:
        raw_p2_obj = json.loads(p2_cap_json) if isinstance(p2_cap_json, str) else p2_cap_json
        ci_default_branches = _normalize_ci_default_branches(raw_p2_obj["ci_default_branches"]) if isinstance(raw_p2_obj, Mapping) and "ci_default_branches" in raw_p2_obj else ()
        conditional_ci_workflows = _normalize_conditional_ci_workflows(raw_p2_obj["conditional_ci_workflows"]) if isinstance(raw_p2_obj, Mapping) and "conditional_ci_workflows" in raw_p2_obj else ()
        ci_discovery_incomplete = bool(raw_p2_obj.get("ci_discovery_incomplete", False)) if isinstance(raw_p2_obj, Mapping) else False
        raw_profile = raw_p2_obj.get("policy_profile") if isinstance(raw_p2_obj, Mapping) else None
        single_lane_rounds = single_lane_p2_convergence_rounds(raw_profile if isinstance(raw_profile, str) else None)
        repo_slug, pr_num, target_sha = _check_repo(repo), _check_int(pr_number, "pr_number", min_value=1), _check_sha(head_sha)
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    if ci_discovery_incomplete:
        return None
    resolved_base_sha, resolved_base_ref = pr_base_sha, pr_base_ref
    if (not resolved_base_ref or not resolved_base_sha) and (fetch_pr_refs is not None or check_ci_passed is None):
        if (pr_refs := (fetch_pr_refs or _gh_fetch_pr_refs)(repo_slug, pr_num)) is None:
            return None
        if pr_refs[0] != target_sha or (resolved_base_ref and pr_refs[2] != resolved_base_ref) or (resolved_base_sha and pr_refs[1] != resolved_base_sha):
            return P2GateDecision("skip", "PR head or base changed", "stale_refs", None, 0, cfg.p2_round_limit)
        resolved_base_sha, resolved_base_ref = resolved_base_sha or pr_refs[1], resolved_base_ref or pr_refs[2]
    if ci_default_branches and ((resolved_base_ref and resolved_base_ref not in ci_default_branches) or (not resolved_base_ref and check_ci_passed is None)):
        return None
    if check_ci_passed is None and isinstance(raw_p2_obj, Mapping) and "conditional_ci_workflows" not in raw_p2_obj and "ci_discovery_incomplete" not in raw_p2_obj and (caller_cfg := os.environ.get("CALLER_CONFIG_PATH", "").strip()):
        from . import init as cm_init
        discovered_cond, caller_cond_ok = cm_init._discover_conditional_pr_ci_workflows(Path(caller_cfg).parent, default_branches=())
        if not caller_cond_ok:
            return None
        known_ci = set(ci_workflows or ())
        conditional_ci_workflows = tuple(w for w in discovered_cond if w["path"] not in known_ci)
    def _refs_state() -> str:
        if fetch_pr_refs is None and (check_ci_passed is not None or not resolved_base_ref):
            return "ok"
        lr = (fetch_pr_refs or _gh_fetch_pr_refs)(repo_slug, pr_num)
        if lr is None:
            return "error"
        return "ok" if lr[0] == target_sha and (not resolved_base_ref or lr[2] == resolved_base_ref) and (not resolved_base_sha or lr[1] == resolved_base_sha) else "stale"
    decisions, raw_entries = cm_decisions.collect_decision_records_from_comments(comments, authorities=decision_authorities), []
    for idx, comment in enumerate(comments):
        if not isinstance(comment, Mapping):
            continue
        author, body = str(((comment.get("user") or {}).get("login")) or ""), str(comment.get("body") or "")
        if not _FULL_SHA_RE.fullmatch(reviewed_sha := audit_labeler_lib.audit_comment_head_sha(body).strip().lower()):
            continue
        created_ts = str(comment.get("created_at") or comment.get("createdAt") or "")
        updated_ts = str(comment.get("updated_at") or comment.get("updatedAt") or created_ts)
        cid = _non_bool_int(comment.get("id")) or 0
        for lane in lanes:
            lane_id = str(lane.get("id") or "")
            if not lane_id or not (verdict := audit_labeler_lib.terminal_audit_trailer_verdict(lane, body, decisions=decisions)) or not trusted_comment_author(lane, author, body, comment.get("id"), reviewed_sha):
                continue
            if reviewed_sha == target_sha and current_verdict_comment_ids is not None and current_verdict_comment_ids.get(lane_id) != cid:
                continue
            if reviewed_sha == target_sha and _is_metadata_only_publication(body):
                print(f"::notice::Code Mower P2 cap skipped for lane {lane_id}: metadata-only audit publication omits structured findings (set publication.include_structured_findings: true to enable P2 graduation).", file=sys.stderr)
            raw_entries.append((reviewed_sha, lane_id, verdict, *_parse_audit_comment_findings(body, verdict=verdict, lane_id=lane_id), updated_ts, created_ts, cid, idx))
            break
    required_ids = {str(ln.get("id") or "") for ln in required_lanes if isinstance(ln, Mapping) and ln.get("id")}
    current_latest: dict[str, tuple[tuple[tuple[int, float], int, int], tuple[Any, ...]]] = {}
    for entry in raw_entries:
        if entry[0] == target_sha:
            rank = (_parse_timestamp(entry[9]), entry[11], entry[12])
            if entry[1] not in current_latest or rank >= current_latest[entry[1]][0]:
                current_latest[entry[1]] = (rank, entry)
    required_ids |= {lid for lid, (_, ent) in current_latest.items() if ent[2] == "blocked"}
    if (
        not required_ids
        or not required_ids.issubset(current_latest)
        or not any(current_latest[lid][1][2] == "done" for lid in required_ids)
        or any(current_latest[lid][1][3] > 0 or current_latest[lid][1][4] > 0 for lid in required_ids)
        or sum(current_latest[lid][1][5] for lid in required_ids) <= 0
    ):
        return None
    head_first: dict[str, tuple[tuple[tuple[int, float], int, int], str]] = {}
    for entry in raw_entries:
        if entry[1] in required_ids and (pts := _parse_timestamp(entry[10]))[0] == 1:
            key = (pts, entry[11], entry[12])
            if entry[0] not in head_first or key < head_first[entry[0]][0]:
                head_first[entry[0]] = (key, entry[10])
    ordered_shas = [sha for sha, _ in sorted(head_first.items(), key=lambda kv: kv[1][0])]
    min_rounds = min(cfg.p2_round_limit, single_lane_rounds) if (not cfg.p2_limit_require_owner and len(required_ids) >= 2) else cfg.p2_round_limit
    if target_sha not in ordered_shas or len(ordered_shas := ordered_shas[: ordered_shas.index(target_sha) + 1]) < min_rounds:
        return None
    compare_fn = compare_heads or _gh_compare_heads
    head_pr_files: Sequence[str] | None = pr_changed_files
    head_pr_files_loaded = pr_changed_files is not None
    evaluated_merge_base = ""
    head_cond_failed = False
    if check_ci_passed is None and conditional_ci_workflows and not head_pr_files_loaded and _conditional_workflows_need_files(conditional_ci_workflows, base_ref=resolved_base_ref):
        head_pr_files_loaded = True
        if fetch_pr_files is not None:
            head_pr_files = fetch_pr_files(repo_slug, pr_num)
        else:
            mb_res0 = _gh_list_pr_files_with_merge_base(repo_slug, pr_num, head_sha=target_sha, base_sha=resolved_base_sha)
            head_pr_files, evaluated_merge_base = mb_res0 if mb_res0 is not None else (None, "")
        if head_pr_files is None:
            head_cond_failed = True
    def _live_ci_state(r: str, s: str) -> str:
        if s == target_sha and head_cond_failed:
            return "failed"
        return _gh_check_ci_state(r, s, pr_number=pr_num, gate_context=gate_context, shadow_gate_context=shadow_gate_context, ci_workflows=ci_workflows, watched_ci_workflows=watched_ci_workflows, expected_base_ref=resolved_base_ref, conditional_ci_workflows=conditional_ci_workflows or None, pr_changed_files=head_pr_files if s == target_sha else None, base_sha=resolved_base_sha)
    ci_state_fn = (lambda r, s: _normalize_ci_result(check_ci_passed(r, s))) if check_ci_passed is not None else _live_ci_state
    diff_by_sha: dict[str, tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = {ordered_shas[0]: ((), ())}
    reset_idx = 0
    for idx in range(1, len(ordered_shas)):
        cmp_res = compare_fn(repo_slug, ordered_shas[idx - 1], ordered_shas[idx])
        if cmp_res is None:
            reset_idx, diff_by_sha[ordered_shas[idx]] = idx, ((), ())
        else:
            diff_by_sha[ordered_shas[idx]] = cmp_res
    verified_shas = ordered_shas[reset_idx:]
    if len(verified_shas) < min_rounds:
        return None
    ci_state_by_sha = {sha: ci_state_fn(repo_slug, sha) for sha in verified_shas}
    ci_by_sha = {sha: (st == "passed") for sha, st in ci_state_by_sha.items()}
    latest_by_hl: dict[tuple[str, str], tuple[tuple[tuple[int, float], int, int], tuple[Any, ...]]] = {}
    hl_counts: dict[tuple[str, str], list[int]] = {}
    for e in raw_entries:
        if e[0] not in ci_by_sha or e[1] not in required_ids:
            continue
        hl = (e[0], e[1])
        st = hl_counts.setdefault(hl, [0, 0])
        ut = _parse_timestamp(e[9])
        st[0] += 1
        st[1] += int(ut[0] == 0)
        rank = (ut, e[11], e[12])
        if hl not in latest_by_hl or rank >= latest_by_hl[hl][0]:
            latest_by_hl[hl] = (rank, e)
    if any(cnt > 1 and bad > 0 for cnt, bad in hl_counts.values()):
        return None
    records = [AuditRoundRecord(e[0], e[1], e[3], e[4], e[5], ci_by_sha[e[0]], e[6], head_first[e[0]][1], e[7], diff_by_sha[e[0]][0], diff_by_sha[e[0]][1], tuple((f.finding_id, f.summary) for f in e[8] if f.finding_id and f.summary)) for _, e in latest_by_hl.values()]
    evaluation = evaluate_p2_cap(records, current_head_sha=target_sha, p2_round_limit=cfg.p2_round_limit, require_owner=cfg.p2_limit_require_owner, required_lanes=required_ids, current_ci_passed=ci_by_sha.get(target_sha, False), single_lane_convergence_rounds=single_lane_rounds)
    if not evaluation.eligible and not evaluation.owner_decision_required:
        if evaluation.reason == "ci_not_passed" and ci_state_by_sha.get(target_sha) == "pending":
            pending_records = [AuditRoundRecord(e[0], e[1], e[3], e[4], e[5], True if e[0] == target_sha else ci_by_sha[e[0]], e[6], head_first[e[0]][1], e[7], diff_by_sha[e[0]][0], diff_by_sha[e[0]][1], tuple((f.finding_id, f.summary) for f in e[8] if f.finding_id and f.summary)) for _, e in latest_by_hl.values()]
            hyp = evaluate_p2_cap(pending_records, current_head_sha=target_sha, p2_round_limit=cfg.p2_round_limit, require_owner=cfg.p2_limit_require_owner, required_lanes=required_ids, current_ci_passed=True, single_lane_convergence_rounds=single_lane_rounds)
            if hyp.eligible or hyp.owner_decision_required:
                pend_stale = P2GateDecision("skip", "PR head or base changed", "stale_refs", None, hyp.counted_rounds, hyp.limit)
                if (rs_pend := _refs_state()) != "ok":
                    return pend_stale if rs_pend == "stale" else None
                fetched_pend = bool(cfg.protected_paths and not head_pr_files_loaded and (fetch_pr_files is not None or check_ci_passed is None))
                pend_files = head_pr_files if head_pr_files_loaded else ((fetch_pr_files(repo_slug, pr_num) if fetch_pr_files is not None else (_gh_list_pr_files(repo_slug, pr_num, head_sha=target_sha, base_sha=resolved_base_sha) if check_ci_passed is None else None)) if cfg.protected_paths else ())
                if fetched_pend and (rs_pend2 := _refs_state()) != "ok":
                    return pend_stale if rs_pend2 == "stale" else None
                pend_protected: tuple[str, ...] = ()
                if cfg.protected_paths and pend_files is not None:
                    try:
                        pend_protected = matched_protected_paths(pend_files, cfg.protected_paths)
                    except ValueError:
                        pend_files = None
                pend_tail = " before owner check-in" if pend_protected else (" before owner decision" if hyp.owner_decision_required else ("" if (cfg.protected_paths and pend_files is None) else " before auto-graduation"))
                return P2GateDecision("pending", _truncate_desc(f"P2 cap {hyp.counted_rounds}/{hyp.limit} reached; waiting for CI{pend_tail}"), "ci_pending_on_head", None, hyp.counted_rounds, hyp.limit)
        return None
    if followup_trusted_authors is not None:
        trusted_grad_authors: tuple[str, ...] = tuple(followup_trusted_authors)
    else:
        actor = posting_actor_login.strip() if isinstance(posting_actor_login, str) and posting_actor_login.strip() else _resolve_posting_actor_login(app_token_active=bool(app_token_active) if app_token_active is not None else os.environ.get("GATE_APP_TOKEN_ACTIVE", "").lower() == "true")
        trusted_grad_authors = (actor,) if actor else ()
    if not _normalize_trusted_authors(trusted_grad_authors):
        return None
    grad_io = io if io is not None else GhP2GraduationIO()
    post_fn: Callable[[str, int, str], int | None] = post_pr_comment if post_pr_comment is not None else grad_io.post_issue_comment
    list_fn: Callable[[str, int], Sequence[Mapping[str, Any] | FollowupIssueComment | str]] | None = list_pr_comments if list_pr_comments is not None else (grad_io.list_issue_comments if post_pr_comment is None else None)
    del_fn: Callable[[str, int], None] | None = delete_pr_comment if delete_pr_comment is not None else (getattr(grad_io, "delete_issue_comment", None) if post_pr_comment is None else None)
    label_fn = add_pr_label or _gh_add_pr_label
    stale_dec = P2GateDecision("skip", "PR head or base changed", "stale_refs", None, evaluation.counted_rounds, evaluation.limit)

    if not cfg.protected_paths:
        pr_files: Sequence[str] | None = ()
    elif head_pr_files_loaded:
        pr_files = head_pr_files
    elif fetch_pr_files is not None:
        pr_files = fetch_pr_files(repo_slug, pr_num)
    else:
        pr_files, evaluated_merge_base = mb_res if (mb_res := _gh_list_pr_files_with_merge_base(repo_slug, pr_num, head_sha=target_sha, base_sha=resolved_base_sha)) is not None else (None, "")
    if cfg.protected_paths and pr_files is None:
        return stale_dec if _refs_state() == "stale" else None
    try:
        matched_protected = matched_protected_paths(pr_files, cfg.protected_paths) if cfg.protected_paths else ()
    except ValueError:
        return None
    if (rs := _refs_state()) != "ok":
        return stale_dec if rs == "stale" else None
    # Protected security/governance paths always require owner check-in; non-protected paths auto-graduate.
    if matched_protected:
        od_lbl, no_lbl = _check_owner_label(owner_decision_label or "owner-decision"), (_check_owner_label(needs_owner_label.strip()) if isinstance(needs_owner_label, str) and needs_owner_label.strip() else "")
        ov_lbl = _check_owner_label(raw_ov.strip()) if isinstance(raw_ov := (os.environ.get("CODE_MOWER_GATE_OVERRIDE_LABEL", "gate:override") if gate_override_label is None else gate_override_label), str) and raw_ov.strip() else ""
        live_events_mode = list_pr_comments is None and post_pr_comment is None
        if live_events_mode:
            if (live_ev := _gh_list_issue_events(repo_slug, pr_num)) is None:
                return None
            eff_events: Sequence[Mapping[str, Any]] | None = live_ev
        else:
            eff_events = events
        bad_bc, bc_ts, bc_count = _base_change_info(eff_events)
        if bad_bc:
            return None
        scope_tag = f"bc={bc_count} scope={_checkin_scope_token(head_sha=target_sha, base_ref=resolved_base_ref, protected_paths=matched_protected, base_change_count=bc_count, merge_base_sha=evaluated_merge_base)}"
        checkin_body = (
            format_p2_owner_checkin_comment(repo_slug=repo_slug, pr_number=pr_num, head_sha=target_sha, evaluation=evaluation, protected_paths=matched_protected, owner_decision_label=od_lbl, needs_owner_label=no_lbl, gate_override_label=ov_lbl).rstrip()
            + f"\n{P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX} head_sha={target_sha} {scope_tag} -->\n"
        )
        posted_new, posted_cid = _post_pr_comment_idempotent(repo_slug=repo_slug, pr_num=pr_num, body=checkin_body, comments=comments, head_sha=target_sha, marker_prefix=P2_OWNER_CHECKIN_MARKER_PREFIX, trusted_authors=trusted_grad_authors, post_fn=post_fn, list_fn=list_fn, delete_fn=del_fn, checkin_scope=scope_tag, min_created_at=bc_ts)
        missing_lbls = [x for x in dict.fromkeys((od_lbl, no_lbl)) if x and x not in labels]
        labels_to_apply = missing_lbls if posted_new else _unapplied_checkin_labels(missing_lbls, comments=comments, events=eff_events, head_sha=target_sha, trusted_authors=trusted_grad_authors, list_fn=list_fn, fetch_live_events=live_events_mode, repo_slug=repo_slug, pr_num=pr_num, checkin_scope=scope_tag, min_created_at=bc_ts)
        if (rs_lbl := _refs_state()) != "ok":
            if posted_new and posted_cid is not None and del_fn is not None:
                with contextlib.suppress(Exception):
                    del_fn(repo_slug, posted_cid)
            return stale_dec if rs_lbl == "stale" else None
        if add_pr_label is None:
            _gh_add_pr_labels(repo_slug, pr_num, labels_to_apply)
        else:
            for lbl in labels_to_apply:
                label_fn(repo_slug, pr_num, lbl)
        return P2GateDecision("pending", _truncate_desc(f"P2 cap {evaluation.counted_rounds}/{evaluation.limit} reached on protected path; owner check-in required"), "owner_checkin_needed", None, evaluation.counted_rounds, evaluation.limit)

    current_findings = tuple({it.finding_id: it for lid in sorted(required_ids) for it in current_latest[lid][1][8]}.values())
    result = execute_p2_graduation(evaluation, repo=repo_slug, pr_number=pr_num, head_sha=target_sha, followup_issue_config=cfg.p2_followup_issue, io=grad_io, findings=current_findings, trusted_authors=trusted_grad_authors, lock_path=lock_path)
    if result.action == "graduated" and result.followup_issue_number is not None:
        if (rs2 := _refs_state()) != "ok":
            return stale_dec if rs2 == "stale" else None
        _post_pr_comment_idempotent(repo_slug=repo_slug, pr_num=pr_num, body=result.graduation_comment_body, comments=comments, head_sha=target_sha, marker_prefix=P2_CAP_GRADUATION_MARKER_PREFIX, trusted_authors=trusted_grad_authors, post_fn=post_fn, list_fn=list_fn, delete_fn=del_fn, followup_issue_ref=result.followup_issue_ref)
        return P2GateDecision("success", _truncate_desc(f"P0/P1 clean; P2 cap {evaluation.counted_rounds}/{evaluation.limit} reached (logged to #{result.followup_issue_number})"), "graduated", result.followup_issue_ref, evaluation.counted_rounds, evaluation.limit)
    if result.action == "owner_decision_needed":
        owner_body = f"{result.graduation_comment_body.rstrip()}\n\n{P2_CAP_OWNER_DECISION_MARKER_PREFIX} head_sha={target_sha} -->\n"
        od_posted, od_cid = _post_pr_comment_idempotent(repo_slug=repo_slug, pr_num=pr_num, body=owner_body, comments=comments, head_sha=target_sha, marker_prefix=P2_CAP_OWNER_DECISION_MARKER_PREFIX, trusted_authors=trusted_grad_authors, post_fn=post_fn, list_fn=list_fn, delete_fn=del_fn)
        if (rs_od := _refs_state()) != "ok":
            if od_posted and od_cid is not None and del_fn is not None:
                with contextlib.suppress(Exception):
                    del_fn(repo_slug, od_cid)
            return stale_dec if rs_od == "stale" else None
        if owner_decision_label and owner_decision_label not in labels:
            label_fn(repo_slug, pr_num, owner_decision_label)
        return P2GateDecision("pending", _truncate_desc(f"P2 cap {evaluation.counted_rounds}/{evaluation.limit} reached; owner decision required"), "owner_decision_needed", None, evaluation.counted_rounds, evaluation.limit)
    return None
