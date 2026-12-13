"""Live gate bridge for fail-closed bounded P2-cap graduation (#1252)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable, Collection, Mapping, Sequence

from . import audit_labeler_lib, audit_publication, decisions as cm_decisions
from .p2_cap import AuditRoundRecord, P2_CAP_GRADUATION_MARKER_PREFIX, P2FollowupFinding, _FULL_SHA_RE, _parse_timestamp, evaluate_p2_cap
from .p2_graduation import CommandRunner, GhP2GraduationIO, P2GraduationIO, _check_int, _check_repo, _check_sha, _default_runner, _normalize_trusted_authors, _truncate_desc, execute_p2_graduation

try:
    from .config import DEFAULT_P2_FOLLOWUP_ISSUE, DEFAULT_P2_LIMIT_REQUIRE_OWNER, P2CapConfig, effective_blocker_severities_from_config, p2_cap_config_from_config, parse_p2_followup_issue, parse_p2_limit_require_owner, parse_p2_round_limit
except ImportError:  # pragma: no cover - standalone tools/ copy fallback
    DEFAULT_P2_LIMIT_REQUIRE_OWNER, DEFAULT_P2_FOLLOWUP_ISSUE = False, "auto"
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
        p2_round_limit: int | None = 6
        p2_limit_require_owner: bool = False
        p2_followup_issue: str | int = "auto"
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
    def p2_cap_config_from_config(config: Mapping[str, Any]) -> P2CapConfig:
        raw_audit = config.get("audit") or {}
        if not isinstance(raw_audit, Mapping):
            raise ValueError("audit must be a mapping")
        return P2CapConfig(parse_p2_round_limit(raw_audit["p2_round_limit"]) if "p2_round_limit" in raw_audit else 6, parse_p2_limit_require_owner(raw_audit["p2_limit_require_owner"]) if "p2_limit_require_owner" in raw_audit else False, parse_p2_followup_issue(raw_audit["p2_followup_issue"]) if "p2_followup_issue" in raw_audit else "auto")

P2_CAP_OWNER_DECISION_MARKER_PREFIX = "<!-- CODE_MOWER_P2_CAP_OWNER_DECISION:"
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
_GATE_CHECK_NAMES = frozenset({"publish code mower gate status", "code-mower/gate"})
_CI_OK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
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


def p2_cap_json_from_config(config: Mapping[str, Any], *, owner_decision_label: str = "", ci_workflows: Sequence[str] | None = ()) -> str:
    """Serialize validated P2-cap gate configuration for workflow env injection."""
    cfg = p2_cap_config_from_config(config)
    effective_limit = None if "P2" not in effective_blocker_severities_from_config(config) else cfg.p2_round_limit
    lbl = _check_owner_label(owner_decision_label.strip()) if owner_decision_label and owner_decision_label.strip() else ""
    payload: dict[str, Any] = {"owner_decision_label": lbl, "p2_followup_issue": cfg.p2_followup_issue, "p2_limit_require_owner": cfg.p2_limit_require_owner, "p2_round_limit": effective_limit}
    if effective_limit is not None and ci_workflows is not None:
        payload["ci_workflows"] = list(_normalize_ci_workflows(ci_workflows))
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
        ci_wfs = _normalize_ci_workflows(data["ci_workflows"]) if "ci_workflows" in data else None
        return P2CapConfig(limit, req_owner, followup), (_check_owner_label(raw_lbl) if raw_lbl else ""), ci_wfs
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


def _run_matches_pr(run: Mapping[str, Any], pr_num: int) -> bool:
    prs = run.get("pull_requests")
    return isinstance(prs, list) and any(isinstance(p, Mapping) and _non_bool_int(p.get("number")) == pr_num for p in prs)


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


def _gh_check_ci_passed(repo: str, sha: str, *, pr_number: int | None = None, gate_context: str = "code-mower/gate", ci_workflows: Sequence[str] | None = None, gh_bin: str = "gh", runner: CommandRunner | None = None, timeout: float = 30.0) -> bool:
    slug, target_sha = _check_repo(repo), _check_sha(sha)
    if pr_number is None:
        return False
    expected_wfs: tuple[str, ...] | None = None
    if ci_workflows is not None:
        try:
            expected_wfs = _normalize_ci_workflows(ci_workflows)
        except ValueError:
            return False
    target_pr = _check_int(pr_number, "pr_number", min_value=1)
    gh_token = os.environ.get("GITHUB_TOKEN") or None
    checks_token = os.environ.get("CODE_MOWER_CHECKS_READ_TOKEN") or gh_token
    run_cmd = runner if runner is not None else _runner_with_token(gh_token)
    checks_cmd = runner if runner is not None else _runner_with_token(checks_token)
    runs_p = run_cmd([gh_bin, "api", f"repos/{slug}/actions/runs?head_sha={target_sha}&per_page=100"], None, timeout)
    checks_p = checks_cmd([gh_bin, "api", f"repos/{slug}/commits/{target_sha}/check-runs?per_page=100"], None, timeout)
    statuses = _gh_fetch_all_commit_statuses(slug, target_sha, gh_bin=gh_bin, run_cmd=run_cmd, timeout=timeout)
    if runs_p.returncode != 0 or checks_p.returncode != 0 or statuses is None:
        return False
    try:
        runs_d, checks_d = json.loads(runs_p.stdout or "{}"), json.loads(checks_p.stdout or "{}")
    except json.JSONDecodeError:
        return False
    if not isinstance(runs_d, Mapping) or not isinstance(runs_d.get("workflow_runs"), list) or not isinstance(checks_d, Mapping) or not isinstance(checks_d.get("check_runs"), list):
        return False
    if ((rc := _non_bool_int(runs_d.get("total_count"))) is not None and rc > len(runs_d["workflow_runs"])) or ((cc := _non_bool_int(checks_d.get("total_count"))) is not None and cc > len(checks_d["check_runs"])):
        return False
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
            return False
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
    if any(str(r.get("status") or "").lower() != "completed" or str(r.get("conclusion") or "").lower() not in _CI_OK_CONCLUSIONS for r in latest_runs.values()):
        return False
    non_gate_statuses = [st for st in statuses if str(st.get("context") or "") != gate_context]
    if any(str(st.get("state") or "").lower() != "success" for st in non_gate_statuses):
        return False
    ignored = _GATE_CHECK_NAMES | {gate_context.strip().lower()}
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
    if any(str(c.get("status") or "").lower() != "completed" or str(c.get("conclusion") or "").lower() not in _CI_OK_CONCLUSIONS for c in latest_chks.values()):
        return False
    if expected_wfs == ():
        return True
    success_actions_suites = {
        sid for c in latest_chks.values()
        if str(c.get("conclusion") or "").lower() == "success"
        and _check_run_app_identity(c)[1] == "github-actions"
        and isinstance(cs := c.get("check_suite"), Mapping)
        and (sid := _non_bool_int(cs.get("id"))) is not None
    }
    pr_ok_runs = [
        r for r in latest_runs.values()
        if str(r.get("conclusion") or "").lower() == "success"
        and str(r.get("event") or "").strip().lower() == "pull_request"
        and _run_matches_pr(r, target_pr)
        and (sid := _non_bool_int(r.get("check_suite_id"))) is not None
        and sid in success_actions_suites
    ]
    if expected_wfs is None:
        return bool(pr_ok_runs)
    for wf in expected_wfs:
        matched = (
            any(str(r.get("_resolved_path") or "") == wf for r in pr_ok_runs)
            if wf.startswith(".github/workflows/")
            else any(wf.lower() in {str(r.get("name") or "").strip().lower(), str(r.get("_resolved_path") or "").lower()} for r in pr_ok_runs)
        )
        if not matched:
            return False
    return True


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


def _gh_post_pr_comment(repo: str, pr_number: int, body: str, *, gh_bin: str = "gh", runner: CommandRunner = _default_runner, timeout: float = 30.0) -> None:
    slug, num = _check_repo(repo), _check_int(pr_number, "pr_number", min_value=1)
    if (p := runner([gh_bin, "api", "-X", "POST", f"repos/{slug}/issues/{num}/comments", "--input", "-"], json.dumps({"body": body}), timeout)).returncode != 0:
        raise RuntimeError(f"gh api pr comment failed (exit {p.returncode})")


def _gh_add_pr_label(repo: str, pr_number: int, label: str, *, gh_bin: str = "gh", runner: CommandRunner = _default_runner, timeout: float = 30.0) -> None:
    slug, num, lbl = _check_repo(repo), _check_int(pr_number, "pr_number", min_value=1), _check_owner_label(label)
    if (p := runner([gh_bin, "api", "-X", "POST", f"repos/{slug}/issues/{num}/labels", "--input", "-"], json.dumps({"labels": [lbl]}), timeout)).returncode != 0:
        raise RuntimeError(f"gh api pr label failed (exit {p.returncode})")


def _pr_comment_already_posted(comments: Sequence[Mapping[str, Any]], *, head_sha: str, marker_prefix: str, trusted_authors: Collection[str], followup_issue_ref: str | None = None) -> bool:
    if not (trusted_set := _normalize_trusted_authors(trusted_authors)):
        return False
    for comment in comments:
        if not isinstance(comment, Mapping):
            continue
        author, body = str(((comment.get("user") or {}).get("login")) or "").strip().lower(), str(comment.get("body") or "")
        if author not in trusted_set or marker_prefix not in body:
            continue
        if marker_prefix == P2_CAP_GRADUATION_MARKER_PREFIX:
            try:
                pl = json.loads(body.split(marker_prefix, 1)[1].split(" -->", 1)[0].strip())
            except json.JSONDecodeError:
                continue
            if isinstance(pl, Mapping) and pl.get("head_sha") == head_sha and (followup_issue_ref is None or pl.get("followup_issue") == followup_issue_ref):
                return True
        elif f"{marker_prefix} head_sha={head_sha} -->" in body:
            return True
    return False


def evaluate_and_graduate_from_gate(
    *, repo: str, pr_number: int, head_sha: str, lanes: Sequence[Mapping[str, Any]], required_lanes: Sequence[Mapping[str, Any]],
    comments: Sequence[Mapping[str, Any]], labels: Collection[str], trusted_comment_author: Callable[[Mapping[str, Any], str, str, object, str | None], bool],
    p2_cap_json: str | Mapping[str, Any] | None, decision_authorities: Sequence[str] = (), current_verdict_comment_ids: Mapping[str, int] | None = None,
    gate_context: str = "code-mower/gate", io: P2GraduationIO | None = None,
    compare_heads: Callable[[str, str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None] | None = None,
    check_ci_passed: Callable[[str, str], bool] | None = None, post_pr_comment: Callable[[str, int, str], None] | None = None,
    add_pr_label: Callable[[str, int, str], None] | None = None, followup_trusted_authors: Collection[str] | None = None,
    posting_actor_login: str | None = None, app_token_active: bool | None = None, lock_path: str | Path | None = None,
) -> P2GateDecision | None:
    """Evaluate P2-cap eligibility from live gate state and execute graduation fail-closed."""
    if (parsed := parse_p2_cap_json(p2_cap_json)) is None or parsed[0].p2_round_limit is None:
        return None
    cfg, owner_decision_label, ci_workflows = parsed
    try:
        repo_slug, pr_num, target_sha = _check_repo(repo), _check_int(pr_number, "pr_number", min_value=1), _check_sha(head_sha)
    except ValueError:
        return None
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
    if not required_ids or not required_ids.issubset(current_latest) or any(current_latest[lid][1][3] > 0 or current_latest[lid][1][4] > 0 for lid in required_ids) or sum(current_latest[lid][1][5] for lid in required_ids) <= 0:
        return None
    head_first: dict[str, tuple[tuple[tuple[int, float], int, int], str]] = {}
    for entry in raw_entries:
        if entry[1] in required_ids and (pts := _parse_timestamp(entry[10]))[0] == 1:
            key = (pts, entry[11], entry[12])
            if entry[0] not in head_first or key < head_first[entry[0]][0]:
                head_first[entry[0]] = (key, entry[10])
    ordered_shas = [sha for sha, _ in sorted(head_first.items(), key=lambda kv: kv[1][0])]
    if target_sha not in ordered_shas or len(ordered_shas := ordered_shas[: ordered_shas.index(target_sha) + 1]) < cfg.p2_round_limit:
        return None
    compare_fn, ci_fn = compare_heads or _gh_compare_heads, check_ci_passed or (lambda r, s: _gh_check_ci_passed(r, s, pr_number=pr_num, gate_context=gate_context, ci_workflows=ci_workflows))
    diff_by_sha: dict[str, tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = {ordered_shas[0]: ((), ())}
    reset_idx = 0
    for idx in range(1, len(ordered_shas)):
        cmp_res = compare_fn(repo_slug, ordered_shas[idx - 1], ordered_shas[idx])
        if cmp_res is None:
            reset_idx, diff_by_sha[ordered_shas[idx]] = idx, ((), ())
        else:
            diff_by_sha[ordered_shas[idx]] = cmp_res
    verified_shas = ordered_shas[reset_idx:]
    if len(verified_shas) < cfg.p2_round_limit:
        return None
    ci_by_sha = {sha: bool(ci_fn(repo_slug, sha)) for sha in verified_shas}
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
    evaluation = evaluate_p2_cap(records, current_head_sha=target_sha, p2_round_limit=cfg.p2_round_limit, require_owner=cfg.p2_limit_require_owner, required_lanes=required_ids, current_ci_passed=ci_by_sha.get(target_sha, False))
    if not evaluation.eligible and not evaluation.owner_decision_required:
        return None
    if followup_trusted_authors is not None:
        trusted_grad_authors: tuple[str, ...] = tuple(followup_trusted_authors)
    else:
        actor = posting_actor_login.strip() if isinstance(posting_actor_login, str) and posting_actor_login.strip() else _resolve_posting_actor_login(app_token_active=bool(app_token_active) if app_token_active is not None else os.environ.get("GATE_APP_TOKEN_ACTIVE", "").lower() == "true")
        trusted_grad_authors = (actor,) if actor else ()
    if not _normalize_trusted_authors(trusted_grad_authors):
        return None
    current_findings = tuple({it.finding_id: it for lid in sorted(required_ids) for it in current_latest[lid][1][8]}.values())
    grad_io, post_fn, label_fn = io if io is not None else GhP2GraduationIO(), post_pr_comment or _gh_post_pr_comment, add_pr_label or _gh_add_pr_label
    result = execute_p2_graduation(evaluation, repo=repo_slug, pr_number=pr_num, head_sha=target_sha, followup_issue_config=cfg.p2_followup_issue, io=grad_io, findings=current_findings, trusted_authors=trusted_grad_authors, lock_path=lock_path)
    if result.action == "graduated" and result.followup_issue_number is not None:
        if not _pr_comment_already_posted(comments, head_sha=target_sha, marker_prefix=P2_CAP_GRADUATION_MARKER_PREFIX, trusted_authors=trusted_grad_authors, followup_issue_ref=result.followup_issue_ref):
            post_fn(repo_slug, pr_num, result.graduation_comment_body)
        return P2GateDecision("success", _truncate_desc(f"P0/P1 clean; P2 cap {evaluation.counted_rounds}/{evaluation.limit} reached (logged to #{result.followup_issue_number})"), "graduated", result.followup_issue_ref, evaluation.counted_rounds, evaluation.limit)
    if result.action == "owner_decision_needed":
        if owner_decision_label and owner_decision_label not in labels:
            label_fn(repo_slug, pr_num, owner_decision_label)
        owner_body = f"{result.graduation_comment_body.rstrip()}\n\n{P2_CAP_OWNER_DECISION_MARKER_PREFIX} head_sha={target_sha} -->\n"
        if not _pr_comment_already_posted(comments, head_sha=target_sha, marker_prefix=P2_CAP_OWNER_DECISION_MARKER_PREFIX, trusted_authors=trusted_grad_authors):
            post_fn(repo_slug, pr_num, owner_body)
        return P2GateDecision("pending", _truncate_desc(f"P2 cap {evaluation.counted_rounds}/{evaluation.limit} reached; owner decision required"), "owner_decision_needed", None, evaluation.counted_rounds, evaluation.limit)
    return None
