"""Read-only, zero-LLM-spend Observe MCP tool engines (`v4.2.0`).

Implements `build_mower_context_payload`, `mower_pr_status`, `mower_needs_you`,
`mower_fleet_prs`, `mower_fleet_health`, `mower_insights`, and
`build_owner_next_action` per `docs/adr-mcp-server.md`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
import errno, json, os, re, shutil, stat, subprocess  # noqa: E401
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import audit_findings, audit_publication, config as cm_config, doctor_checks, doctor_fleet, fleet_exec, mcp_server, policy_profiles, policy_spec, vendor_families
from .github_app.policy_parity import _CHECK_RUN_HEADERS, _LINE_NUM_RE
from .github_app.reconciler import DEFAULT_PROTECTED_PATH_PREFIXES, _OWNER_HOLD_LABELS

OBSERVE_SCHEMA_VERSION, OBSERVE_CAPABILITY_CLASS = "1.0", "observe"
RANKING_DISABLED_REASON = "never_rank_on_raw_blocking_rate_alone"
LIVE_EVALUATION_KINDS = frozenset({"live_shadow", "live_enforced"})
DEFAULT_TIMEOUT_SECONDS, MAX_EVALUATIONS_BYTES, MAX_FLEET_PRS_PER_REPO = 15.0, 2 * 1024 * 1024, 50
_SHA40_RE, _REPO_ID_RE, _ACTION_RE, _PR_REF_RE = re.compile(r"^[0-9a-f]{40}\Z"), re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)?\Z"), re.compile(r"^[a-z0-9_-]{1,64}\Z"), re.compile(r"\bPR\s+#(\d+)\b")
_CR_TRUNCATED_FOOTER_RE, _CR_SUMMARY_COUNT_RE = re.compile(r"^Showing [1-9][0-9]* of [1-9][0-9]*\+? findings \(truncated\)\.\Z"), re.compile(r"\.\s+Findings:\s+([0-9]{1,7})\.")
_SEV_RANK, _PASS_VERDICTS, _BLOCKED_VERDICTS = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}, frozenset({"pass", "passed", "success"}), frozenset({"block", "blocked", "fail", "failed", "failure", "error"})
_FAILING_CHECK_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "action_required", "startup_failure"})
_NON_BLOCKING_READY_LANE_STATES = _PASS_VERDICTS | frozenset({"excluded", "skipped"})
_TRUSTED_CLOUD_APPS = frozenset({"code-mower", "code-mower-gate", "code-mower-cloud-gate", "code-mower-app"})
_TRUSTED_GATE_CREATORS = frozenset({f"{slug}[bot]" for slug in _TRUSTED_CLOUD_APPS})
_TRUSTED_AUDIT_CREATORS = _TRUSTED_GATE_CREATORS
_CANONICAL_CACHE_LANES = tuple(sorted({c for c, _ in mcp_server.ALLOWED_LANES.values()}))
_OWNER_HOLD_TOKENS = ("protected_path", "protected path", "p2_round_limit", "p2_waiver", "owner check-in", "owner_approval", "owner approval", "owner_decision", "owner decision", "owner_hold", "owner hold", "test_integrity_guard", "test integrity")
_BASELINE_PROTECTED_PATHS = (*DEFAULT_PROTECTED_PATH_PREFIXES, "code-mower.yml", "docs/CODEOWNERS")


def _clean(raw: Any, *, max_chars: int = 160) -> str:
    return mcp_server._sanitize_text(raw.replace("\u2028", " ").replace("\u2029", " "), max_chars=max_chars) if isinstance(raw, str) else ""
def _md_escape(text: str) -> str:
    return text.replace("`", "'").replace("[", "(").replace("]", ")")
def _validate_repo(repo: Any) -> str:
    if not isinstance(repo, str) or repo != repo.strip() or ".." in repo:
        raise ValueError("repo must be a valid owner/repo slug")
    try:
        return fleet_exec.validate_repo(repo)
    except fleet_exec.RunnerError as exc:
        raise ValueError(str(exc)) from None
def _validate_pr(pr: Any) -> int:
    if type(pr) is not int or not (1 <= pr < 2**53):
        raise ValueError("pr must be a positive integer")
    return pr
def _norm_sha(raw: Any) -> str | None:
    return sha if isinstance(raw, str) and _SHA40_RE.fullmatch(sha := raw.strip().lower()) else None
def _envelope(payload: dict[str, Any], markdown: str) -> dict[str, Any]:
    return {"schema_version": OBSERVE_SCHEMA_VERSION, "capability_class": OBSERVE_CAPABILITY_CLASS, "read_only": True, **payload, "markdown": markdown}
def _seq_maps(raw: Any) -> list[Mapping[str, Any]]:
    return [it for it in raw if isinstance(it, Mapping)] if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) else []

def build_owner_next_action(*, repo_id: int | str, pr_number: int, action: str = "review_and_decide") -> dict[str, str]:
    """Build a passive owner review link (`codemower.com/app/prs/<repoId>/<prNumber>`)."""
    pr_num = _validate_pr(pr_number)
    if type(repo_id) is int and repo_id >= 1:
        safe_id = str(repo_id)
    elif isinstance(repo_id, str) and (cleaned := repo_id.strip()) and ".." not in cleaned and _REPO_ID_RE.fullmatch(cleaned):
        safe_id = cleaned
    else:
        raise ValueError("repo_id must be a positive int or safe identifier string")
    if not isinstance(action, str) or not _ACTION_RE.fullmatch(action):
        raise ValueError("action must be a safe lowercase identifier")
    return {"actor": "owner", "action": action, "url": f"https://codemower.com/app/prs/{safe_id}/{pr_num}"}
def _gh_get_json(endpoint: str) -> Any:
    if not (gh := shutil.which("gh")):
        raise RuntimeError("gh CLI is not installed")
    proc = subprocess.run([gh, "api", "--method", "GET", endpoint], shell=False, capture_output=True, text=True, check=False, timeout=DEFAULT_TIMEOUT_SECONDS)
    if proc.returncode != 0:
        raise RuntimeError(f"gh api GET failed: {_clean(proc.stderr or f'exit {proc.returncode}', max_chars=120)}")
    return json.loads(proc.stdout or "null")
def _norm_lane(raw: Any) -> str:
    cleaned = str(raw or "").strip().lower().replace("_", "-")
    if not cleaned:
        return ""
    for suffix in ("-cli-audit", "-audit", "-cli"):
        if cleaned.endswith(suffix) and len(cleaned) > len(suffix):
            return cleaned[:-len(suffix)]
    return cleaned
def _merge_cloud_verdict(existing: str | None, incoming: str) -> str:
    if existing is None:
        return incoming
    if "blocked" in {existing, incoming}:
        return "blocked"
    if "pending" in {existing, incoming}:
        return "pending"
    return "pass"
def _cr_order_key(cr: Mapping[str, Any], idx: int) -> tuple[str, int, int]:
    ts = str(cr.get("started_at") or cr.get("completed_at") or "").strip()
    parsed = mcp_server._parse_utc_timestamp(ts) if ts else None
    cid = cr.get("id") if type(cr.get("id")) is int and cr["id"] > 0 else 0
    return (parsed[1] if parsed is not None else "", cid, idx)
def _parse_ts(raw: Any) -> float | None:
    parsed = mcp_server._parse_utc_timestamp(raw) if isinstance(raw, str) and raw.strip() else None
    return parsed[0] if parsed is not None else None
def _parse_check_runs_resp(resp: Any) -> tuple[list[Mapping[str, Any]], bool]:
    if not isinstance(resp, Mapping) or not isinstance(resp.get("check_runs"), list):
        return [], True
    items = _seq_maps(resp["check_runs"])
    total = resp.get("total_count")
    return items, (len(items) >= 100 or len(items) < len(resp["check_runs"]) or (type(total) is int and total > len(items)))
def _cr_is_newer(cand: tuple[str, int, int], prev: tuple[str, int, int] | None) -> bool:
    if prev is None:
        return True
    if cand[0] and prev[0]:
        return cand >= prev
    if cand[1] > 0 and prev[1] > 0:
        return (cand[1], cand[2]) >= (prev[1], prev[2])
    return cand >= prev
def _check_run_pr_refs(cr: Mapping[str, Any]) -> tuple[set[int], set[int]]:
    pr_refs = {p["number"] for p in _seq_maps(cr.get("pull_requests")) if type(p.get("number")) is int}
    out = cr.get("output") if isinstance(cr.get("output"), Mapping) else {}
    summary_head = out.get("summary").split("\n", 1)[0] if isinstance(out.get("summary"), str) else ""
    text_prs = {int(m.group(1)) for fld in (out.get("title"), summary_head) if isinstance(fld, str) for m in _PR_REF_RE.finditer(fld)}
    return pr_refs, text_prs
def _check_run_matches_pr(cr: Mapping[str, Any], pr_num: int, head_sha: str) -> bool:
    expected_sha = _norm_sha(head_sha)
    if not expected_sha or _norm_sha(cr.get("head_sha")) != expected_sha:
        return False
    pr_entries = [p for p in _seq_maps(cr.get("pull_requests")) if type(p.get("number")) is int]
    if any(
        p["number"] == pr_num
        and isinstance(p.get("head"), Mapping)
        and p["head"].get("sha") is not None
        and _norm_sha(p["head"].get("sha")) != expected_sha
        for p in pr_entries
    ):
        return False
    pr_refs, text_prs = _check_run_pr_refs(cr)
    return not (pr_refs and pr_num not in pr_refs) and not (text_prs and text_prs != {pr_num}) and (pr_num in pr_refs or text_prs == {pr_num})
def _extract_check_run_findings(cr: Mapping[str, Any], *, lane: str, head_sha: str) -> tuple[list[dict[str, Any]], bool, int | None]:
    out = cr.get("output") if isinstance(cr.get("output"), Mapping) else {}
    summary_str = out.get("summary") if isinstance(out.get("summary"), str) else ""
    cm = _CR_SUMMARY_COUNT_RE.search(summary_str.split("\n", 1)[0])
    declared = int(cm.group(1)) if cm is not None else None
    raw_text = out.get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        return [], True, declared
    norm_text = raw_text.replace("\r\n", "\n")
    if "\r" in norm_text:
        return [], True, declared
    lines = norm_text.rstrip("\n").split("\n")
    if len(lines) < 5 or lines[0] != "### Findings" or lines[1] != "" or (spec := _CHECK_RUN_HEADERS.get(lines[2])) is None or lines[3] != spec[1]:
        return [], True, declared
    cols, parsed, is_truncated = spec[0], [], False
    tail = lines[4:]
    for idx, row in enumerate(tail):
        if row == "":
            rest = tail[idx + 1:]
            if len(rest) == 1 and _CR_TRUNCATED_FOOTER_RE.fullmatch(rest[0]):
                is_truncated = True
                break
            return [], True, declared
        if not (row.startswith("| ") and row.endswith(" |")):
            if idx == len(tail) - 1 and row.endswith("...") and parsed:
                is_truncated = True
                break
            return [], True, declared
        cells = row[2:-2].split(" | ")
        if len(cells) != cols:
            return [], True, declared
        fid, sev, raw_file, raw_line, title = (c.strip() for c in cells[:5])
        sev_up = sev.upper()
        if not fid or sev_up not in _SEV_RANK or len(raw_file) < 3 or not (raw_file.startswith("`") and raw_file.endswith("`")) or _LINE_NUM_RE.fullmatch(raw_line) is None or not title:
            return [], True, declared
        parsed.append({"finding_id": fid, "lane": lane, "severity": sev_up, "file": raw_file[1:-1], "line": int(raw_line), "title": title, "summary": title, "head_sha": head_sha})
    if declared is not None and declared > len(parsed):
        is_truncated = True
    return (parsed, is_truncated, declared) if parsed else ([], True, declared)
def _is_trusted_audit_check_run(cr: Mapping[str, Any]) -> bool:
    app_slug = str((cr.get("app") or {}).get("slug") or "").strip().lower() if isinstance(cr.get("app"), Mapping) else ""
    cr_creator = str((cr.get("creator") or {}).get("login") or "").strip().lower() if isinstance(cr.get("creator"), Mapping) else ""
    return app_slug in _TRUSTED_CLOUD_APPS and (not cr_creator or cr_creator in _TRUSTED_AUDIT_CREATORS)
def _hydrate_pr_from_gh(repo: str, obj: Mapping[str, Any], pr_num: int, *, cache_root: Path | str | None = None) -> dict[str, Any]:
    head = obj.get("head") if isinstance(obj.get("head"), Mapping) else {}
    base_repo = (obj.get("base") or {}).get("repo") if isinstance(obj.get("base"), Mapping) else {}
    repo_id = base_repo["id"] if isinstance(base_repo, Mapping) and type(base_repo.get("id")) is int else repo
    head_sha = _norm_sha(head.get("sha"))
    is_draft = obj.get("draft") is True or obj.get("isDraft") is True
    labels = {str(it.get("name") or "").strip().lower() for it in _seq_maps(obj.get("labels")) if it.get("name")}
    statuses = _seq_maps(_gh_get_json(f"repos/{repo}/commits/{head_sha}/statuses?per_page=100")) if head_sha else []
    trusted_st = [s for s in statuses if isinstance(s.get("creator"), Mapping) and str(s["creator"].get("login") or "").strip().lower() in _TRUSTED_GATE_CREATORS]
    gate = next((s for s in trusted_st if s.get("context") == "code-mower/gate"), {})
    gate_authoritative = bool(gate)
    gate_ts = _parse_ts(gate.get("updated_at") or gate.get("created_at"))
    state_raw, desc = str(gate.get("state") or "pending").lower(), str(gate.get("description") or "")
    raw_owner_hold = bool(labels & _OWNER_HOLD_LABELS) or any("owner-hold" in lb for lb in labels) or (state_raw != "success" and any(tok in desc.lower() for tok in _OWNER_HOLD_TOKENS))
    owner_hold = (not is_draft) and raw_owner_hold
    gate_state = "ready" if state_raw == "success" else ("needs_you" if raw_owner_hold else ("needs_fix" if state_raw in {"failure", "error"} else "waiting"))
    lane_verdicts, findings, truncated = [], [], (len(statuses) >= 100 or (not gate and any(s.get("context") == "code-mower/gate" for s in statuses)))
    if head_sha:
        cloud_verdicts: dict[str, str] = {}
        cr_findings: dict[str, list[dict[str, Any]]] = {}
        cr_truncated: dict[str, bool] = {}
        cr_counts: dict[str, int] = {}
        blocker_ts_max: float | None = None
        pending_ts_max: float | None = None
        unstarted_pending = False
        try:
            cr_items, cr_incomplete = _parse_check_runs_resp(_gh_get_json(f"repos/{repo}/commits/{head_sha}/check-runs?per_page=100"))
            truncated = truncated or cr_incomplete
            colliding_names: set[str] = set()
            seen_cr_ids = {c["id"] for c in cr_items if type(c.get("id")) is int}
            for cr in cr_items:
                raw_name = str(cr.get("name") or "").strip()
                if _is_trusted_audit_check_run(cr) and raw_name.lower().startswith("code-mower/audit/") and _norm_sha(cr.get("head_sha")) == head_sha:
                    pr_refs, text_prs = _check_run_pr_refs(cr)
                    if (pr_refs and pr_num not in pr_refs) or (text_prs and text_prs != {pr_num}):
                        colliding_names.add(raw_name)
            for cname_raw in sorted(colliding_names):
                try:
                    extra_items, extra_inc = _parse_check_runs_resp(_gh_get_json(f"repos/{repo}/commits/{head_sha}/check-runs?check_name={quote(cname_raw, safe='')}&filter=all&per_page=100"))
                    truncated = truncated or extra_inc
                    for er in extra_items:
                        er_id = er.get("id")
                        if type(er_id) is int and er_id in seen_cr_ids:
                            continue
                        if type(er_id) is int:
                            seen_cr_ids.add(er_id)
                        cr_items.append(er)
                except Exception:  # noqa: BLE001
                    truncated = True
            latest_cr: dict[str, tuple[tuple[str, int, int], str, Mapping[str, Any]]] = {}
            for idx, cr in enumerate(cr_items):
                cname = str(cr.get("name") or "").strip().lower()
                if _is_trusted_audit_check_run(cr) and cname.startswith("code-mower/audit/") and (ln := _norm_lane(cname.removeprefix("code-mower/audit/"))) and _check_run_matches_pr(cr, pr_num, head_sha):
                    done = str(cr.get("status") or "").strip().lower() == "completed"
                    concl = str(cr.get("conclusion") or "").strip().lower() if done else ""
                    verdict = "pass" if concl == "success" else ("blocked" if concl in _FAILING_CHECK_CONCLUSIONS else "pending")
                    okey = _cr_order_key(cr, idx)
                    prev = latest_cr.get(ln)
                    if _cr_is_newer(okey, prev[0] if prev is not None else None):
                        latest_cr[ln] = (okey, verdict, cr)
            for ln, (_, verdict, cr) in latest_cr.items():
                cloud_verdicts[ln] = verdict
                if verdict == "blocked":
                    if (cts := _parse_ts(cr.get("completed_at") or cr.get("started_at"))) is not None:
                        blocker_ts_max = cts if blocker_ts_max is None else max(blocker_ts_max, cts)
                    parsed_f, f_trunc, f_count = _extract_check_run_findings(cr, lane=ln, head_sha=head_sha)
                    cr_findings[ln] = parsed_f
                    cr_truncated[ln] = f_trunc
                    if f_count is not None:
                        cr_counts[ln] = f_count
                elif verdict == "pending":
                    if (pts := _parse_ts(cr.get("started_at") or cr.get("completed_at"))) is not None:
                        pending_ts_max = pts if pending_ts_max is None else max(pending_ts_max, pts)
                    else:
                        unstarted_pending = True
        except Exception:  # noqa: BLE001
            truncated = True
        seen_st_lanes: set[str] = set()
        for st in trusted_st:
            creator_login = str((st.get("creator") or {}).get("login") or "").strip().lower()
            ctx = str(st.get("context") or "").strip().lower()
            if creator_login in _TRUSTED_AUDIT_CREATORS and ctx.startswith("code-mower/audit/") and (ln := _norm_lane(ctx.removeprefix("code-mower/audit/"))) and ln not in seen_st_lanes:
                seen_st_lanes.add(ln)
                sval = str(st.get("state") or "pending").lower()
                verdict = "pass" if sval == "success" else ("blocked" if sval in {"failure", "error"} else "pending")
                cloud_verdicts[ln] = _merge_cloud_verdict(cloud_verdicts.get(ln), verdict)
                sts = _parse_ts(st.get("updated_at") or st.get("created_at"))
                if verdict == "blocked":
                    if sts is not None:
                        blocker_ts_max = sts if blocker_ts_max is None else max(blocker_ts_max, sts)
                    if not cr_findings.get(ln):
                        cr_truncated[ln] = True
                elif verdict == "pending" and sts is not None:
                    pending_ts_max = sts if pending_ts_max is None else max(pending_ts_max, sts)
        if gate_state == "ready" and gate_ts is not None:
            if blocker_ts_max is not None and blocker_ts_max > gate_ts:
                gate_state, gate_authoritative = "needs_fix", False
            elif unstarted_pending or (pending_ts_max is not None and pending_ts_max > gate_ts):
                gate_state, gate_authoritative = "waiting", False
        af_by_lane: dict[str, Mapping[str, Any]] = {}
        af_findings_by_lane: dict[str, list[Mapping[str, Any]]] = {}
        try:
            af = audit_findings.fetch_audit_findings(repo=repo, pr=pr_num, sha=head_sha, verdicts_dir=cache_root, local_only=True)
            for af_ln in _seq_maps(af.get("lanes")):
                if (ln := _norm_lane(af_ln.get("lane"))) and ln not in af_by_lane:
                    af_by_lane[ln] = af_ln
            for raw_f in _seq_maps(af.get("findings")):
                fln = _norm_lane(raw_f.get("lane"))
                af_findings_by_lane.setdefault(fln, []).append(raw_f)
        except audit_findings.AuditFindingsError as exc:
            blocked_cloud = [ln for ln, v in cloud_verdicts.items() if v == "blocked"]
            has_complete_cloud_blockers = bool(blocked_cloud) and all(bool(cr_findings.get(ln)) and not cr_truncated.get(ln, False) for ln in blocked_cloud)
            if exc.code != "NO_VERDICTS_FOUND" or (gate_state == "needs_fix" and not has_complete_cloud_blockers):
                truncated = True
        for ln, verdict in cloud_verdicts.items():
            lane_trunc, lane_count = False, cr_counts.get(ln)
            if verdict == "blocked":
                if cr_findings.get(ln):
                    lane_trunc = cr_truncated.get(ln, False)
                    findings.extend({**f, **({"blocking": False} if gate_state == "ready" else {})} for f in cr_findings[ln])
                else:
                    lane_trunc = True
            elif verdict == "pending":
                if (af_ln := af_by_lane.get(ln)) is not None and str(af_ln.get("verdict") or "").strip().lower() in _BLOCKED_VERDICTS:
                    lane_trunc = True
                    findings.extend({**dict(f), "head_sha": head_sha, **({"blocking": False} if "blocking" not in f and gate_state == "ready" else {})} for f in af_findings_by_lane.get(ln, ()))
            truncated = truncated or lane_trunc
            lane_verdicts.append({"lane": ln, "verdict": verdict, "head_sha": head_sha, **({"findings_truncated": True} if lane_trunc else {}), **({"finding_count": lane_count} if type(lane_count) is int else {})})
        for ln, af_ln in af_by_lane.items():
            if ln in cloud_verdicts:
                continue
            af_verdict = str(af_ln.get("verdict") or "").strip().lower()
            af_count = af_ln.get("finding_count")
            lane_trunc = af_ln.get("findings_available") is False or af_ln.get("findings_truncated") is True or (af_verdict in _BLOCKED_VERDICTS and not af_findings_by_lane.get(ln))
            truncated = truncated or lane_trunc
            lane_verdicts.append({"lane": ln, "verdict": af_verdict, "head_sha": head_sha, **({"findings_truncated": lane_trunc} if (lane_trunc or "findings_truncated" in af_ln) else {}), **({"finding_count": af_count} if type(af_count) is int else {})})
            findings.extend({**dict(f), "head_sha": head_sha, **({"blocking": False} if "blocking" not in f and (gate_state == "ready" or af_verdict in _PASS_VERDICTS) else {})} for f in af_findings_by_lane.get(ln, ()))
        for fln, flist in af_findings_by_lane.items():
            if fln not in cloud_verdicts and fln not in af_by_lane:
                findings.extend({**dict(f), "head_sha": head_sha, **({"blocking": False} if "blocking" not in f and gate_state == "ready" else {})} for f in flist)
        has_blocking_finding = any(f.get("blocking") is not False and str(f.get("severity") or "P2").strip().upper() in {"P0", "P1", "P2"} for f in findings)
        if gate_state == "needs_fix" and not has_blocking_finding and not any(lv["verdict"] in _BLOCKED_VERDICTS for lv in lane_verdicts):
            truncated = True
    final_gate_state = "waiting" if is_draft else gate_state
    final_holds = [] if is_draft else ([desc] if (desc and state_raw != "success") else ([] if not owner_hold else ["owner_hold_label"]))
    return {"repo": repo, "repo_id": repo_id, "pr": pr_num, "head_sha": head_sha, "draft": is_draft, "title": obj.get("title") or "", "branch": head.get("ref") or "", "gate_state": final_gate_state, "gate_authoritative": gate_authoritative, "holds": final_holds, "lane_verdicts": lane_verdicts, "findings": findings, "coverage_truncated": truncated}

def _default_pr_fetcher(repo: str, pr: int, *, cache_root: Path | str | None = None) -> dict[str, Any]:
    if not isinstance(pr_obj := _gh_get_json(f"repos/{repo}/pulls/{pr}"), Mapping):
        raise RuntimeError("unexpected PR payload from GitHub API")
    return _hydrate_pr_from_gh(repo, pr_obj, pr, cache_root=cache_root)
def _default_pr_list_fetcher(repo: str, *, cache_root: Path | str | None = None) -> list[dict[str, Any]]:
    if not isinstance(raw := _gh_get_json(f"repos/{repo}/pulls?state=open&per_page=100"), list):
        raise RuntimeError("unexpected pull list payload from GitHub API")
    valid = [it for it in raw if isinstance(it, Mapping) and type(it.get("number")) is int and it["number"] >= 1]
    rows = [_hydrate_pr_from_gh(repo, it, it["number"], cache_root=cache_root) for it in valid[:MAX_FLEET_PRS_PER_REPO]]
    if (len(raw) >= 100 or len(valid) > MAX_FLEET_PRS_PER_REPO) and rows:
        rows[0]["coverage_truncated"] = True
    return rows
def _extract_lane_authors(raw_cfg: Mapping[str, Any] | None) -> dict[str, str]:
    lanes = raw_cfg.get("lanes") if isinstance(raw_cfg, Mapping) and isinstance(raw_cfg.get("lanes"), Mapping) else {}
    return {k: mcp_server._lane_author_lane(k, v) for k, v in lanes.items() if isinstance(k, str) and isinstance(v, Mapping)}
def _resolve_policy_view(*, workspace_path: Path | str | None, policy_config: Mapping[str, Any] | None) -> tuple[dict[str, Any], str, dict[str, str]]:
    lane_authors: dict[str, str] = {}
    if policy_config is not None:
        if policy_config.get("schema") == "code_mower.policyControlKnobs.v1":
            view, source = dict(policy_config), "control_knobs"
        else:
            if policy_spec._is_v2_version(policy_config.get("version")):
                cfg, source = policy_spec.compile_policy_spec_to_config(policy_spec.parse_policy_spec(policy_config)), "policy_v2"
            else:
                if issues := cm_config.validate_config(policy_config):
                    raise ValueError(f"invalid repository policy: {_clean(issues[0].message, max_chars=120)}")
                cfg, source = policy_config, "config_v1"
            view, lane_authors = policy_profiles.build_control_knobs_view(cfg), _extract_lane_authors(cfg)
    else:
        cfg, source = {}, "default"
        if workspace_path is not None:
            ws = Path(workspace_path)
            if ws.is_symlink() or not ws.exists() or not ws.is_dir():
                raise ValueError("workspace_path must be an existing non-symlink directory")
            if any((ws / rel).exists() or (ws / rel).is_symlink() for rel in (cm_config.POLICY_SPEC_REL_PATH, cm_config.LEGACY_CONFIG_REL_PATH)):
                try:
                    cfg, _, source = cm_config.load_repo_config_with_source(ws)
                    if source == "config_v1" and (issues := cm_config.validate_config(cfg)):
                        raise cm_config.ConfigError(issues[0].message)
                except cm_config.ConfigError as exc:
                    raise ValueError(f"invalid repository policy: {_clean(str(exc), max_chars=120)}") from None
                lane_authors = _extract_lane_authors(cfg)
        view = policy_profiles.build_control_knobs_view(cfg)
    prot = {**(view.get("protected_paths") or {}), "paths": list(dict.fromkeys((*_BASELINE_PROTECTED_PATHS, *((view.get("protected_paths") or {}).get("paths") or ()))))}
    return mcp_server._sanitize_policy({**view, "protected_paths": prot}), source, lane_authors
def _evaluate_provenance(*, declared_builder: str | None, observed_commit_builders: Sequence[str] | None, candidate_lanes: Sequence[str], lane_authors: Mapping[str, str] | None = None) -> tuple[dict[str, Any], list[str]]:
    decl_raw = _clean(declared_builder, max_chars=64) if isinstance(declared_builder, str) and declared_builder.strip() else None
    decl_res = vendor_families.resolve_vendor(decl_raw) if decl_raw is not None else None
    decl_canon, decl_fam = ((decl_res[0] or decl_res[1]), decl_res[1]) if decl_res is not None else (None, None)
    obs_tokens, obs_ai_fams, unknown_obs, obs_human = [], [], [], False
    for raw in observed_commit_builders or ():
        if not (tok := _clean(raw, max_chars=64)):
            continue
        if (res := vendor_families.resolve_vendor(tok)) is None:
            unknown_obs.append(tok)
            obs_tokens.append(tok)
        else:
            canon, fam = res[0] or res[1], res[1]
            if canon not in obs_tokens:
                obs_tokens.append(canon)
            obs_human = obs_human or (fam == "human")
            if fam != "human" and fam not in obs_ai_fams:
                obs_ai_fams.append(fam)
    fail_closed, reason, status = False, "ok", "verified"
    if (decl_raw is not None and decl_res is None) or unknown_obs:
        status, fail_closed, reason = "provenance_conflict", True, "unrecognized_builder_vendor"
    elif len(obs_ai_fams) > 1:
        conflict = decl_fam is not None and decl_fam not in obs_ai_fams
        status, fail_closed, reason = ("provenance_conflict", True, "declared_conflicts_with_observed") if conflict else ("mixed_builders", False, "multiple_observed_author_vendors")
    elif (len(obs_ai_fams) == 1 and decl_fam is not None and decl_fam != obs_ai_fams[0]) or (not obs_ai_fams and obs_human and decl_fam not in {None, "human"}):
        status, fail_closed, reason = "provenance_conflict", True, "declared_conflicts_with_observed"
    elif not obs_ai_fams and not obs_human:
        status, reason = "unverified", "no_observed_commit_builders"
    lanes, lmap = list(dict.fromkeys(str(lane).strip() for lane in candidate_lanes if isinstance(lane, str) and lane.strip())), (lane_authors or {})
    authors = [] if fail_closed else list(dict.fromkeys([*(t for t in obs_tokens if vendor_families.resolve_vendor_family(t) != "human"), *([decl_canon] if decl_canon and decl_fam != "human" else [])]))
    eligible = [] if fail_closed else [lane for lane in lanes if not any(vendor_families.same_vendor_family(lmap.get(lane, lane), auth) for auth in authors)]
    return {"status": status, "fail_closed": fail_closed, "reason": reason, "declared_builder": decl_canon or decl_raw, "observed_commit_builders": obs_tokens, "excluded_reviewers": [lane for lane in lanes if lane not in eligible]}, eligible
def build_mower_context_payload(*, repo: str | None = None, workspace_path: Path | str | None = None, branch: str = "", base_ref: str = "main", policy_config: Mapping[str, Any] | None = None, declared_builder: str | None = None, observed_commit_builders: Sequence[str] | None = None, configured_lanes: Sequence[str] | None = None) -> dict[str, Any]:
    """Build the `mower_context` Observe payload with policy, provenance, and eligible reviewers."""
    repo_slug = _validate_repo(repo.strip()) if (repo is not None and repo.strip()) else None
    if repo_slug is None and workspace_path is not None and not Path(workspace_path).is_symlink() and Path(workspace_path).is_dir() and (detected := doctor_checks.detect_repo_slug(Path(workspace_path))):
        repo_slug = _validate_repo(detected)
    view, source, lane_authors = _resolve_policy_view(workspace_path=workspace_path, policy_config=policy_config)
    policy_lanes = (view.get("reviewer_lanes") or {}).get("merge_authority")
    raw_lanes = configured_lanes if configured_lanes is not None else (policy_lanes if (source != "default" and policy_lanes is not None) else (policy_lanes or ("claude", "codex")))
    provenance, eligible = _evaluate_provenance(declared_builder=declared_builder, observed_commit_builders=observed_commit_builders, candidate_lanes=raw_lanes, lane_authors=lane_authors)
    safe_branch, safe_base = _clean(branch, max_chars=120), _clean(base_ref, max_chars=120) or "main"
    sev, prot = view.get("severities") or {}, (view.get("protected_paths") or {}).get("paths") or []
    policy = {"source": source, "profile": (view.get("profile") or {}).get("name", "team"), "blocking_severities": list(sev.get("blocking") or ("P0", "P1", "P2")), "advisory_severities": list(sev.get("advisory") or ("P3",)), "p2_round_limit": sev.get("p2_round_limit"), "p2_limit_require_owner": bool(sev.get("p2_limit_require_owner", False)), "protected_paths": list(prot), "merge_authority_lanes": list(raw_lanes)}
    md = "\n".join([f"### Code Mower Context ({_md_escape(repo_slug or 'unknown-repo')})", f"- Branch: `{_md_escape(safe_branch or 'unknown')}` -> `{_md_escape(safe_base)}`", f"- Policy: `{policy['profile']}` (blocking: {', '.join(policy['blocking_severities'])}; p2_round_limit: {policy['p2_round_limit']}; protected paths: {len(prot)})", f"- Provenance: `{provenance['status']}` (eligible reviewers: {', '.join(eligible) or 'none'})", f"- Link: {f'https://github.com/{repo_slug}' if repo_slug else 'https://codemower.com/app'}"])
    return _envelope({"repo": repo_slug, "branch": safe_branch, "base_ref": safe_base, "policy": policy, "provenance": provenance, "eligible_reviewers": eligible}, md)
def _effective_blocker_sevs(record: Mapping[str, Any]) -> set[str]:
    pol = record.get("policy") if isinstance(record.get("policy"), Mapping) else {}
    pol_sevs = pol.get("severities") if isinstance(pol.get("severities"), Mapping) else {}
    for cand in (record.get("blocker_severities"), pol.get("blocking_severities"), pol_sevs.get("blocking")):
        if isinstance(cand, Sequence) and not isinstance(cand, (str, bytes)) and cand:
            if parsed := ({str(s).strip().upper() for s in cand if isinstance(s, str)} & set(_SEV_RANK)):
                return parsed
    if isinstance(prof := record.get("policy_profile") or pol.get("profile"), str) and prof.strip():
        try:
            return set(policy_profiles.resolve_policy_profile(prof).blocking_severities)
        except ValueError:
            pass
    return {"P0", "P1", "P2"}
def _evaluate_pr_evidence(record: Mapping[str, Any], *, requested_head_sha: str | None = None) -> dict[str, Any]:
    repo, pr_num = _validate_repo(record.get("repo")), _validate_pr(record.get("pr", record.get("pr_number")))
    repo_id = record.get("repo_id", record.get("repository_id"))
    safe_repo_id: int | str = repo_id if (type(repo_id) is int and repo_id > 0) or (isinstance(repo_id, str) and repo_id.strip()) else repo
    current_head, blocker_sevs = _norm_sha(record.get("head_sha")), _effective_blocker_sevs(record)
    lane_verdicts, stale_verdicts, passing_lanes, blocking_lanes, active_blockers, stale_findings, seen_active = [], [], [], [], [], [], set()

    def _add_finding(raw_f: Mapping[str, Any], *, inherited_lane: str = "", inherited_sha: str | None = None) -> None:
        f_sha = _norm_sha(raw_f.get("head_sha")) if raw_f.get("head_sha") is not None else inherited_sha
        sev = s if (s := str(raw_f.get("severity") or "P2").strip().upper()) in _SEV_RANK else "P2"
        raw_fid = str(raw_f.get("finding_id") or raw_f.get("id") or "").strip()
        fid = raw_fid if audit_publication.FINDING_ID_RE.fullmatch(raw_fid) else _clean(raw_fid, max_chars=64)
        lane, summary = _clean(str(raw_f.get("lane") or inherited_lane or "unknown"), max_chars=48), _clean(str(raw_f.get("summary") or raw_f.get("message") or raw_f.get("title") or ""), max_chars=160)
        exact = bool(current_head and f_sha == current_head)
        entry = {"finding_id": fid, "lane": lane, "severity": sev, "summary": summary, "file": _clean(str(raw_f.get("file") or raw_f.get("path") or ""), max_chars=120), "head_sha": f_sha, "stale": not exact, "superseded": not exact}
        if not exact:
            stale_findings.append(entry)
        elif raw_f.get("blocking") is not False and sev in blocker_sevs and (key := (lane, sev, fid, summary)) not in seen_active:
            seen_active.add(key)
            active_blockers.append(entry)

    raw_lanes = record.get("lane_verdicts") if record.get("lane_verdicts") is not None else record.get("lanes")
    lane_items = [{"lane": k, **v} for k, v in raw_lanes.items() if isinstance(v, Mapping)] if isinstance(raw_lanes, Mapping) else _seq_maps(raw_lanes)
    lane_truncated = bool(record.get("coverage_truncated"))
    for item in lane_items:
        lane_name, verdict, lane_sha = _clean(str(item.get("lane") or item.get("lane_id") or "unknown"), max_chars=48), _clean(str(item.get("verdict") or item.get("status") or "pending"), max_chars=32).lower(), _norm_sha(item.get("head_sha"))
        exact = bool(current_head and lane_sha == current_head)
        item_findings = _seq_maps(item.get("findings"))
        item_count = item.get("finding_count")
        has_trunc_meta = "findings_truncated" in item or "findings_available" in item or type(item_count) is int
        item_truncated = (
            item.get("findings_truncated") is True
            or item.get("findings_available") is False
            or ("findings" in item and type(item_count) is int and item_count > len(item_findings))
        )
        if exact and item_truncated:
            lane_truncated = True
        lv = {
            "lane": lane_name,
            "verdict": verdict,
            "head_sha": lane_sha,
            "stale": not exact,
            "superseded": not exact,
            "passing_proof": exact and verdict in _PASS_VERDICTS,
            **({"findings_truncated": item_truncated} if has_trunc_meta else {}),
            **({"finding_count": item_count} if type(item_count) is int else {}),
        }
        lane_verdicts.append(lv)
        (stale_verdicts if not exact else (passing_lanes if verdict in _PASS_VERDICTS else (blocking_lanes if verdict in _BLOCKED_VERDICTS else []))).append(lv if not exact else lane_name)
        for f_item in item_findings:
            _add_finding({**dict(f_item), **({"blocking": False} if "blocking" not in f_item and verdict in _PASS_VERDICTS else {})}, inherited_lane=lane_name, inherited_sha=lane_sha)
    for key in ("findings", "blocking_findings"):
        for f_item in _seq_maps(record.get(key)):
            _add_finding(f_item)

    active_blockers.sort(key=lambda f: (_SEV_RANK.get(f["severity"], 9), f["lane"], f["finding_id"], f["summary"]))
    is_draft = record.get("draft") is True or record.get("isDraft") is True
    holds = [_clean(h, max_chars=120) for h in (record.get("holds") or ()) if isinstance(h, str) and h.strip()]
    raw_gate = _clean(str(record.get("gate_state") or ""), max_chars=32).lower()
    owner_needed = (not is_draft) and (raw_gate == "needs_you" or record.get("protected_path_hold") is True or record.get("p2_waiver_checkin") is True or record.get("p2_round_limit_reached") is True or any(tok in h.lower() for h in holds for tok in _OWNER_HOLD_TOKENS))
    has_non_pass = any(lv["stale"] or lv["verdict"] not in _PASS_VERDICTS for lv in lane_verdicts)
    stale_only = bool(lane_verdicts) and len(stale_verdicts) == len(lane_verdicts)
    if is_draft:
        gate_state = "waiting"
    elif record.get("gate_authoritative") is True and current_head and raw_gate in {"ready", "waiting", "needs_fix", "needs_you"}:
        gate_state = "needs_you" if owner_needed else ("waiting" if (raw_gate == "ready" and stale_only) else raw_gate)
    else:
        non_ready = raw_gate in {"waiting", "pending", "needs_fix", "needs_you", "blocked", "fail", "failure", "error"}
        gate_state = "needs_you" if owner_needed else ("needs_fix" if (active_blockers or blocking_lanes or raw_gate in {"needs_fix", "blocked", "fail", "failure", "error"}) else ("ready" if (current_head and not non_ready and not has_non_pass and (raw_gate in {"ready", "pass", "success"} or bool(passing_lanes))) else "waiting"))
    return {"repo": repo, "repo_id": safe_repo_id, "pr": pr_num, "head_sha": current_head, "draft": is_draft, "requested_head_stale": bool(requested_head_sha and _norm_sha(requested_head_sha) != current_head), "title": _clean(record.get("title") or "", max_chars=160), "branch": _clean(record.get("branch") or "", max_chars=120), "gate_state": gate_state, "holds": holds, "owner_action_needed": owner_needed, "lane_verdicts": lane_verdicts, "passing_lanes": passing_lanes, "blocking_lanes": blocking_lanes, "stale_verdicts": stale_verdicts, "active_blockers": active_blockers, "stale_findings": stale_findings, "highest_blocker_severity": active_blockers[0]["severity"] if active_blockers else None, "next_action": build_owner_next_action(repo_id=safe_repo_id, pr_number=pr_num) if owner_needed else None, "_truncated": lane_truncated}

def mower_pr_status(*, repo: str, pr: int, head_sha: str | None = None, pr_fetcher: Callable[[str, int], Mapping[str, Any] | None] | None = None, cache_root: Path | str | None = None) -> dict[str, Any]:
    """Read-only exact-HEAD gate status, lane verdicts, sorted blockers, and passive next_action."""
    safe_repo, pr_num = _validate_repo(repo), _validate_pr(pr)
    req_sha = _norm_sha(head_sha) if head_sha is not None else None
    if head_sha is not None and req_sha is None:
        raise ValueError("head_sha must be a 40-character lowercase hexadecimal SHA")
    try:
        fetched = _default_pr_fetcher(safe_repo, pr_num, cache_root=cache_root) if pr_fetcher is None else pr_fetcher(safe_repo, pr_num)
        if not isinstance(fetched, Mapping):
            raise RuntimeError("PR fetcher returned no data")
    except Exception as exc:  # noqa: BLE001
        err = _clean(str(exc) or exc.__class__.__name__, max_chars=120)
        return _envelope({"repo": safe_repo, "pr": pr_num, "head_sha": req_sha, "offline": True, "coverage_complete": False, "coverage": {"complete": False, "reason": "offline"}, "gate_state": "unknown", "lane_verdicts": [], "passing_lanes": [], "active_blockers": [], "stale_verdicts": [], "stale_findings": [], "next_action": None, "error": err}, f"### PR #{pr_num} ({safe_repo}) — Offline\n- Coverage incomplete (`offline`): {err}\n- PR: https://github.com/{safe_repo}/pull/{pr_num}")
    record = {**dict(fetched), "repo": safe_repo, "pr": pr_num}
    if cache_root is not None and (exact_sha := _norm_sha(record.get("head_sha"))):
        raw_existing = record.get("lane_verdicts") if record.get("lane_verdicts") is not None else record.get("lanes")
        existing = [{"lane": k, **v} for k, v in raw_existing.items() if isinstance(v, Mapping)] if isinstance(raw_existing, Mapping) else _seq_maps(raw_existing)
        seen_c = {_norm_lane(lv.get("lane") or lv.get("lane_id")) for lv in existing if _norm_sha(lv.get("head_sha")) == exact_sha}
        pending_c = {_norm_lane(lv.get("lane") or lv.get("lane_id")) for lv in existing if _norm_sha(lv.get("head_sha")) == exact_sha and str(lv.get("verdict") or "").strip().lower() == "pending"}
        extra: list[dict[str, Any]] = []
        extra_findings: list[dict[str, Any]] = []
        for lane in _CANONICAL_CACHE_LANES:
            norm_ln = _norm_lane(lane)
            is_pending_cloud = norm_ln in pending_c
            if norm_ln in seen_c and not is_pending_cloud:
                continue
            try:
                res = mcp_server.audit_verdict_get(safe_repo, pr_num, exact_sha, lane, cache_root=cache_root)
            except mcp_server.VerdictLookupError as exc:
                if exc.code in {"PATH_CONTAINMENT", "PATH_TRAVERSAL"}:
                    raise
                record["coverage_truncated"] = True
                continue
            if res.get("found"):
                c_findings = _seq_maps(res.get("findings"))
                c_verdict = str(res.get("verdict") or "").strip().lower()
                c_count = res.get("finding_count")
                if is_pending_cloud:
                    if c_verdict in _BLOCKED_VERDICTS:
                        record["coverage_truncated"] = True
                        extra_findings.extend({**dict(f), "lane": str(f.get("lane") or norm_ln), "head_sha": exact_sha} for f in c_findings)
                    continue
                c_truncated = (
                    res.get("findings_truncated") is True
                    or (type(c_count) is int and c_count > len(c_findings))
                    or (c_verdict in _BLOCKED_VERDICTS and not c_findings)
                )
                if c_truncated:
                    record["coverage_truncated"] = True
                extra.append({
                    "lane": lane,
                    "verdict": c_verdict,
                    "head_sha": exact_sha,
                    "findings": c_findings,
                    "findings_truncated": c_truncated,
                    **({"finding_count": c_count} if type(c_count) is int else {}),
                })
        if extra:
            record["lane_verdicts"] = [*existing, *extra]
        if extra_findings:
            record["findings"] = [*_seq_maps(record.get("findings")), *extra_findings]
    ev = _evaluate_pr_evidence(record, requested_head_sha=req_sha)
    truncated = ev.pop("_truncated")
    complete, reason = bool(ev["head_sha"]) and not truncated, ("missing_head_sha" if not ev["head_sha"] else ("truncated" if truncated else None))
    lines = [f"### PR #{pr_num} ({safe_repo}) — `{ev['gate_state']}`", f"- HEAD: `{ev['head_sha'] or 'unknown'}` | Active blockers: {len(ev['active_blockers'])} | Stale excluded: {len(ev['stale_verdicts']) + len(ev['stale_findings'])}", f"- PR: https://github.com/{safe_repo}/pull/{pr_num}", *([f"- Owner action: {ev['next_action']['url']}"] if ev["next_action"] else ())]
    return _envelope({**ev, "offline": False, "coverage_complete": complete, "coverage": {"complete": complete, **({"reason": reason} if reason else {})}}, "\n".join(lines))

def _scan_fleet_prs(*, repos: Sequence[str] | str | None, pr_list_fetcher: Callable[[str], Sequence[Mapping[str, Any]]] | None, cache_root: Path | str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
    if repos is not None:
        target_repos, cfg_err = doctor_fleet._parse_repo_list(repos), None
    elif "CODE_MOWER_FLEET_REPOS" in os.environ:
        target_repos, cfg_err = doctor_fleet._parse_repo_list(str(os.environ.get("CODE_MOWER_FLEET_REPOS") or "").strip()), None
    else:
        cfg, err = doctor_fleet._load_fleet_config(fleet_config=None, env=os.environ, home=None)
        target_repos, cfg_err = ([], _clean(err.message, max_chars=120)) if err is not None else (doctor_fleet._parse_repo_list(cfg.get("repos")), None)
    fetcher = (lambda r: _default_pr_list_fetcher(r, cache_root=cache_root)) if pr_list_fetcher is None else pr_list_fetcher
    evaluated, failed_repos, offline, truncated = [], [], False, False
    for repo in target_repos:
        try:
            items = fetcher(repo)
            if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
                raise RuntimeError("invalid PR list response")
            for raw in _seq_maps(items):
                ev = _evaluate_pr_evidence({**dict(raw), "repo": repo})
                truncated = truncated or ev.pop("_truncated") or (not ev["head_sha"])
                evaluated.append(ev)
        except Exception:  # noqa: BLE001
            failed_repos.append(repo)
            offline = True
    complete = bool(target_repos) and (not failed_repos) and (cfg_err is None) and (not truncated)
    reason = cfg_err or ("offline" if failed_repos else ("no_repos_configured" if not target_repos else ("truncated" if truncated else None)))
    return evaluated, {"repos_requested": len(target_repos), "repos_scanned": len(target_repos) - len(failed_repos), "failed_repos": failed_repos, "complete": complete, **({"reason": reason} if reason else {})}, offline

def _classify_pr_readiness(ev: Mapping[str, Any]) -> str:
    """Shared readiness classification for `mower_fleet_prs` and `mower_needs_you`."""
    if ev.get("draft") is True:
        return "waiting"
    state = ev.get("gate_state")
    return state if state in {"ready", "waiting", "needs_fix", "needs_you"} else "waiting"


def _is_actionable_pr(ev: Mapping[str, Any]) -> bool:
    """True only for non-draft PRs classified as `needs_you` or `needs_fix`."""
    return _classify_pr_readiness(ev) in {"needs_you", "needs_fix"}


def mower_needs_you(*, repos: Sequence[str] | str | None = None, pr_list_fetcher: Callable[[str], Sequence[Mapping[str, Any]]] | None = None, cache_root: Path | str | None = None) -> dict[str, Any]:
    """Scan fleet repos for open PRs needing owner action, sorting exact-HEAD P0->P1->P2 first."""
    evaluated, coverage, offline = _scan_fleet_prs(repos=repos, pr_list_fetcher=pr_list_fetcher, cache_root=cache_root)
    items = [{"repo": ev["repo"], "repo_id": ev["repo_id"], "pr": ev["pr"], "head_sha": ev["head_sha"], "draft": bool(ev.get("draft")), "title": ev["title"], "gate_state": _classify_pr_readiness(ev), "owner_action_needed": bool(ev.get("owner_action_needed")), "holds": ev["holds"], "highest_blocker_severity": ev["highest_blocker_severity"], "active_blockers": ev["active_blockers"], "stale_excluded_count": len(ev["stale_verdicts"]) + len(ev["stale_findings"]), "next_action": ev["next_action"] or build_owner_next_action(repo_id=ev["repo_id"], pr_number=ev["pr"])} for ev in evaluated if _is_actionable_pr(ev)]
    items.sort(key=lambda it: (_SEV_RANK.get(str(it["highest_blocker_severity"]), 9), -len(it["active_blockers"]), it["repo"], it["pr"]))
    needs_you_count = sum(1 for it in items if it["gate_state"] == "needs_you")
    needs_fix_count = sum(1 for it in items if it["gate_state"] == "needs_fix")
    md = "\n".join([f"### Needs You ({len(items)} PR(s))", *[f"- `{it['repo']}#{it['pr']}` [{it['highest_blocker_severity'] or ('blocked' if it['gate_state'] == 'needs_fix' else 'hold')}] `[untrusted title: {_md_escape(it['title'])}]` — {it['next_action']['url']}" for it in items[:20]], "- Dashboard: https://codemower.com/app", *([f"- Coverage incomplete ({coverage.get('reason', 'incomplete')})."] if not coverage["complete"] else ())])
    return _envelope({"offline": offline, "coverage": coverage, "count": len(items), "needs_you_count": needs_you_count, "needs_fix_count": needs_fix_count, "items": items}, md)

def mower_fleet_prs(*, repos: Sequence[str] | str | None = None, pr_list_fetcher: Callable[[str], Sequence[Mapping[str, Any]]] | None = None, cache_root: Path | str | None = None) -> dict[str, Any]:
    """Cross-repo open PR readiness summary with stale-HEAD evidence marked superseded."""
    evaluated, coverage, offline = _scan_fleet_prs(repos=repos, pr_list_fetcher=pr_list_fetcher, cache_root=cache_root)
    counts, prs, superseded_total, draft_total = {"ready": 0, "waiting": 0, "needs_fix": 0, "needs_you": 0}, [], 0, 0
    for ev in evaluated:
        readiness = _classify_pr_readiness(ev)
        counts[readiness] += 1
        is_draft = bool(ev.get("draft"))
        if is_draft:
            draft_total += 1
        superseded_n = len(ev["stale_verdicts"]) + len(ev["stale_findings"])
        superseded_total += superseded_n
        prs.append({"repo": ev["repo"], "repo_id": ev["repo_id"], "pr": ev["pr"], "head_sha": ev["head_sha"], "draft": is_draft, "title": ev["title"], "branch": ev["branch"], "readiness": readiness, "active_blockers": ev["active_blockers"], "superseded_verdicts": ev["stale_verdicts"], "superseded_findings": ev["stale_findings"], "stale_evidence_count": superseded_n, "next_action": ev["next_action"]})
    summary = {"total": len(prs), **counts, "actionable": counts["needs_you"] + counts["needs_fix"], "draft": draft_total, "superseded_evidence_count": superseded_total}
    links = [f"- `{it['repo']}#{it['pr']}` (`{it['readiness']}`) — {(it['next_action']['url'] if it['next_action'] else 'https://github.com/' + it['repo'] + '/pull/' + str(it['pr']))}" for it in prs[:20]]
    md = "\n".join([f"### Fleet PRs ({summary['total']} open: {counts['ready']} ready, {counts['waiting']} waiting, {counts['needs_fix']} needs_fix, {counts['needs_you']} needs_you)", *links, "- Dashboard: https://codemower.com/app", *([f"- Coverage incomplete ({coverage.get('reason', 'incomplete')})."] if not coverage["complete"] else ())])
    return _envelope({"offline": offline, "coverage": coverage, "summary": summary, "prs": prs}, md)

def mower_fleet_health(*, fleet_config_path: Path | str | None = None, health_runner: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Strictly passive fleet health check (`skip_smoke=True`, zero live smoke or mutations)."""
    cfg_path = Path(fleet_config_path) if fleet_config_path is not None else None
    if cfg_path is not None and cfg_path.is_symlink():
        raise ValueError("fleet_config_path must not be a symlink")
    worker_host: str | None = None
    if (env_wh := str(os.environ.get("CODE_MOWER_FLEET_WORKER_HOST") or "").strip()):
        worker_host = doctor_fleet._validate_fleet_host(env_wh, "CODE_MOWER_FLEET_WORKER_HOST")
    else:
        cfg, cfg_err = doctor_fleet._load_fleet_config(fleet_config=cfg_path, env=os.environ, home=None)
        if cfg_err is None and isinstance(cfg_wh := cfg.get("worker_host"), str) and cfg_wh.strip():
            worker_host = cfg_wh.strip()
    try:
        raw = (doctor_fleet.run_fleet_doctor if health_runner is None else health_runner)(fleet_config=cfg_path, worker_host=worker_host, skip_smoke=True, prune_merged_branches=False)
        report = raw.as_dict() if hasattr(raw, "as_dict") else dict(raw)
    except Exception as exc:  # noqa: BLE001
        err = _clean(str(exc) or exc.__class__.__name__, max_chars=160)
        return _envelope({"passive_only": True, "smoke_skipped": True, "offline": True, "coverage": {"complete": False, "reason": "offline"}, "status": "offline", "repos": [], "summary": {"checks": 0, "passed": 0, "warnings": 0, "failures": 0, "skipped": 0}, "checks": [], "error": err}, f"### Fleet Health — Offline\n- Passive health probe failed: {err}\n- Dashboard: https://codemower.com/app")
    checks = mcp_server._sanitize_policy(report.get("checks") or [])
    repos = [r for r in (report.get("repos") or ()) if isinstance(r, str) and mcp_server.REPO_SLUG_RE.fullmatch(r)]
    offline = any(isinstance(c, Mapping) and ((c.get("name") == "fleet.release_target" and isinstance(c.get("detail"), Mapping) and c["detail"].get("source") == "local_fallback") or any(w in str(c.get("message") or "").lower() for w in ("offline", "unreachable", "timed out"))) for c in checks)
    probe_failed = (not repos) or any(isinstance(c, Mapping) and ((str(c.get("name") or "") in {"fleet.config", "fleet.repos"} and c.get("status") != "pass") or (str(c.get("name") or "").startswith(("fleet.repo.", "fleet.credentials.", "fleet.cloud_gate", "fleet.release_target")) and c.get("status") == "fail") or (isinstance(c.get("detail"), Mapping) and bool(c["detail"].get("github_error")))) for c in checks)
    complete, status, summary = (not offline) and (not probe_failed), _clean(str(report.get("status") or "unknown"), max_chars=32), mcp_server._sanitize_policy(report.get("summary") or {"checks": len(checks)})
    md = "\n".join([f"### Fleet Health — `{status}` (passive, smoke skipped)", f"- Repos ({len(repos)}): {', '.join(f'`{r}`' for r in repos) or 'none'}", f"- Checks: {summary.get('checks', len(checks))} total, {summary.get('failures', 0)} failed, {summary.get('warnings', 0)} warnings", "- Dashboard: https://codemower.com/app"])
    return _envelope({"passive_only": True, "smoke_skipped": True, "offline": offline, "coverage": {"complete": complete, **({"reason": "offline" if offline else "incomplete_fleet_checks"} if not complete else {})}, "status": status, "target_version": _clean(str(report.get("target_version") or ""), max_chars=32) or None, "repos": repos, "summary": summary, "checks": checks}, md)

def _load_evaluations(source: Any, window_days: int) -> tuple[list[Mapping[str, Any]], bool]:
    if source is None:
        env_path = str(os.environ.get("CODE_MOWER_GATE_EVALUATIONS_PATH") or "").strip()
        source = Path(env_path).expanduser() if env_path else Path.home() / ".cache" / "code-mower-audits" / "gate_evaluations.json"
    if callable(source):
        try:
            return _seq_maps(source(window_days=window_days)), False
        except TypeError:
            return _seq_maps(source()), False
    if isinstance(source, Sequence) and not isinstance(source, (str, bytes, bytearray)):
        return _seq_maps(source), False
    if not isinstance(source, (Path, str)):
        raise ValueError("unsupported evaluations_source")
    try:
        fd = os.open(Path(source), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return [], True
        raise
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_EVALUATIONS_BYTES:
            raise ValueError("evaluations file must be a regular file <= 2MB")
        raw = fh.read(MAX_EVALUATIONS_BYTES + 1)
    if len(raw) > MAX_EVALUATIONS_BYTES:
        raise ValueError("evaluations file exceeds size limit")
    if not (text := raw.decode("utf-8").strip()):
        return [], False
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = [json.loads(ln) for ln in text.splitlines() if ln.strip()]
    return ((_seq_maps(parsed["evaluations"]) if "evaluations" in parsed else [parsed]) if isinstance(parsed, Mapping) else _seq_maps(parsed)), False
def mower_insights(*, window_days: int = 30, evaluations_source: Callable[..., Sequence[Mapping[str, Any]]] | Sequence[Mapping[str, Any]] | Path | str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """30-day live `gate_evaluations` metrics (excludes `historical_replay` and raw-rate ranking)."""
    if type(window_days) is not int or not (1 <= window_days <= 365):
        raise ValueError("window_days must be an integer between 1 and 365")
    now_utc = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_ts, cutoff_ts, offline, missing_src, error_msg, raw_records = now_utc.timestamp(), (now_utc - timedelta(days=window_days)).timestamp(), False, False, None, []
    try:
        raw_records, missing_src = _load_evaluations(evaluations_source, window_days)
    except Exception as exc:  # noqa: BLE001
        offline, error_msg = True, _clean(str(exc) or exc.__class__.__name__, max_chars=120)
    excl, live_rows = {"historical_replay": 0, "unknown_kind": 0, "outside_window": 0, "missing_timestamp": 0}, []
    for idx, row in enumerate(raw_records):
        kind = str(row.get("evaluation_kind") or "").strip()
        if kind == "historical_replay":
            excl["historical_replay"] += 1
        elif kind not in LIVE_EVALUATION_KINDS:
            excl["unknown_kind"] += 1
        elif (pts := mcp_server._parse_utc_timestamp(row.get("event_at") or row.get("created_at"))) is None:
            excl["missing_timestamp"] += 1
        elif pts[0] < cutoff_ts or pts[0] > now_ts:
            excl["outside_window"] += 1
        else:
            live_rows.append((pts[0], idx, row))
    counts = {"live_shadow": 0, "live_enforced": 0, "blocked": 0, "ready": 0, "waivers": 0, "telemetry": 0, "explicit_fixes": 0}
    pr_history: dict[tuple[str, int], list[tuple[float, int, str, str | None, bool, bool, bool, frozenset[str], frozenset[str]]]] = {}
    reviewer_stats: dict[str, dict[str, int]] = {}
    for ts_key, idx, row in live_rows:
        kind, state, row_sha = str(row.get("evaluation_kind") or ""), str(row.get("gate_state") or row.get("verdict") or "").strip().lower(), _norm_sha(row.get("head_sha"))
        is_code_blocked, is_ready = state in {"needs_fix", "blocked", "fail", "failure"}, state in {"ready", "pass", "passed", "success"}
        row_waivers = row["waiver_count"] if type(row.get("waiver_count")) is int and row["waiver_count"] > 0 else int(row.get("waived") is True)
        has_tel = (isinstance(row.get("usage_telemetry"), Mapping) and bool(row["usage_telemetry"])) or row.get("telemetry_complete") is True
        exp_fix = row.get("verified_blocked_to_ready_fix") is True or str(row.get("outcome") or "").lower() == "blocked_to_ready_fix"
        for k, inc in (("live_shadow", int(kind == "live_shadow")), ("live_enforced", int(kind == "live_enforced")), ("blocked", int(is_code_blocked or state == "needs_you")), ("ready", int(is_ready)), ("waivers", row_waivers), ("telemetry", int(has_tel)), ("explicit_fixes", int(exp_fix))):
            counts[k] += inc
        blk_lanes, pass_lanes, all_ready_ok = set(), set(), True
        for lr in _seq_maps(row.get("lane_summaries")):
            if not (lane_id := vendor_families.canonicalize_lane_alias(str(lr.get("lane_id") or lr.get("lane") or ""))):
                continue
            l_sha = _norm_sha(lr.get("head_sha"))
            lst = "stale" if (str(lr.get("freshness") or "").lower() == "stale" or (l_sha and row_sha and l_sha != row_sha)) else str(lr.get("status") or lr.get("verdict") or "").lower()
            if lst in _BLOCKED_VERDICTS:
                blk_lanes.add(lane_id)
            elif lst in _PASS_VERDICTS:
                pass_lanes.add(lane_id)
            all_ready_ok = all_ready_ok and (lst in _NON_BLOCKING_READY_LANE_STATES)
            b = reviewer_stats.setdefault(lane_id, {"evaluations_count": 0, "blocked_count": 0, "verified_blocked_to_ready_fixes": 0, "waivers_count": 0, "telemetry_present": 0})
            for k, inc in (("evaluations_count", 1), ("blocked_count", int(lst in _BLOCKED_VERDICTS)), ("verified_blocked_to_ready_fixes", int(lst in _PASS_VERDICTS and (exp_fix or lr.get("verified_blocked_to_ready_fix") is True))), ("waivers_count", int(lr.get("waived") is True)), ("telemetry_present", int(has_tel))):
                b[k] += inc
        if (repo_key := str(row.get("repository_id") or row.get("repo") or "")) and type(pr_num := row.get("pr_number", row.get("pr"))) is int and pr_num > 0:
            pr_history.setdefault((repo_key, pr_num), []).append((ts_key, idx, "code_blocked" if is_code_blocked else ("ready" if is_ready else "other"), row_sha, row_waivers > 0, exp_fix, is_ready and bool(pass_lanes) and all_ready_ok, frozenset(blk_lanes), frozenset(pass_lanes)))
    inferred_fixes = 0
    for events in pr_history.values():
        blocked_sha, prior_blk = None, frozenset()
        for _, _, st, sha, waived, exp_fix, verified_ready, blk_lanes, pass_lanes in sorted(events):
            if waived:
                blocked_sha, prior_blk = None, frozenset()
            elif st == "code_blocked" and blk_lanes:
                blocked_sha, prior_blk = sha, blk_lanes
            elif st == "ready" and blocked_sha is not None:
                if verified_ready and not exp_fix and sha is not None and sha != blocked_sha and (recovered := prior_blk & pass_lanes):
                    inferred_fixes += 1
                    for lid in recovered:
                        reviewer_stats[lid]["verified_blocked_to_ready_fixes"] += 1
                blocked_sha, prior_blk = None, frozenset()
    sample_size, verified_fixes, complete = len(live_rows), counts["explicit_fixes"] + inferred_fixes, (not offline) and (not missing_src)
    coverage_pct, reason = (round((counts["telemetry"] / sample_size) * 100.0, 2) if sample_size else 0.0), (error_msg or ("source_not_found" if missing_src else None))
    reviewers = [{"lane": lane, "evaluations_count": st["evaluations_count"], "blocked_count": st["blocked_count"], "verified_blocked_to_ready_fixes": st["verified_blocked_to_ready_fixes"], "waivers_count": st["waivers_count"], "sample_size": st["evaluations_count"], "telemetry_coverage_pct": round((st["telemetry_present"] / st["evaluations_count"]) * 100.0, 2) if st["evaluations_count"] else 0.0} for lane, st in sorted(reviewer_stats.items())]
    if not complete:
        safe_reason = _md_escape(reason or "incomplete")
        md = "\n".join([
            f"### Code Mower Insights ({window_days}d live evaluations) — Evaluation data unavailable",
            f"- **Evaluation data unavailable** (`coverage.complete: false`, reason: `{safe_reason}`). No activity or outcome totals can be inferred from missing or incomplete telemetry.",
            f"- Fairness: `{RANKING_DISABLED_REASON}` | Dashboard: https://codemower.com/app/insights",
        ])
    else:
        md = "\n".join([
            f"### Code Mower Insights ({window_days}d live evaluations)",
            f"- Activity: {sample_size} live evaluation(s), {counts['blocked']} blocked (excluded {excl['historical_replay']} historical_replay, {excl['unknown_kind']} unknown).",
            f"- Verified outcomes: {verified_fixes} Blocked -> Ready fix(es), {counts['waivers']} waiver(s), {coverage_pct}% telemetry coverage.",
            f"- Fairness: `{RANKING_DISABLED_REASON}` | Dashboard: https://codemower.com/app/insights",
        ])
    return _envelope({"window_days": window_days, "offline": offline, "coverage": {"complete": complete, **({"reason": reason} if reason else {})}, "ranking_disabled_reason": RANKING_DISABLED_REASON, "activity": {"evaluations_count": sample_size, "blocked_count": counts["blocked"], "ready_count": counts["ready"], "live_shadow_count": counts["live_shadow"], "live_enforced_count": counts["live_enforced"]}, "verified_outcomes": {"verified_blocked_to_ready_fixes": verified_fixes, "waivers_count": counts["waivers"], "sample_size": sample_size, "telemetry_coverage_pct": coverage_pct, "distinct_prs": len(pr_history)}, "exclusions": excl, "reviewers": reviewers, **({"error": error_msg} if error_msg else {})}, md)
