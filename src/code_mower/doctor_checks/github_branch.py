"""GitHub branch protection doctor checks."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import re
import urllib.parse
from typing import Any, Mapping, Sequence

from code_mower.config import ALLOWED_BRANCH_PROTECTION_STAGES, BranchProtectionConfig, load_config_text

from .common import DoctorCheck, STATUS_FAIL, STATUS_PASS, STATUS_WARN
from .github_api import _github_api_json, _github_api_list, _github_api_patch_json, _github_api_put_json

GITHUB_ACTIONS_APP_ID = 15368
ANY_SOURCE_PATCH_APP_ID = -1
DEFAULT_GATE_STATUS_CONTEXT = "code-mower/gate"
MAX_CHECK_RUN_PAGES = 5
_SHA40_RE, _APP_SLUG_RE = re.compile(r"^[0-9a-f]{40}$"), re.compile(r"^[a-z0-9-]+$")
_CODE_MOWER_INTERNAL_CHECK_RE = re.compile(r"(?:code[-_\s]?mower|^(?:gate|label|publish|recompute|reconcile|prepare|audit|dispatch)(?:\s*/.*)?$|^(?:publish|recompute|reconcile)\b.*\bgate\b|^(?:prepare\s+)?shadow\s+audit\b|^local\s+audit\b|^audit\s*\([^)]+\)$|\b(?:codex|claude|devin|cursor|gitar|muse|antigravity|grok)[-_ ]?(?:audit|clear[-_ ]?stale|labeler)\b|\b(?:clear[-_ ]?stale|audit[-_ ]?labeler|fix[-_ ]?round[-_ ]?dispatch|gate[-_ ]?health|lane[-_ ]?mac[-_ ]?runner)\b)", re.IGNORECASE)
def is_code_mower_internal_check(name: str, *, required_status_context: str = DEFAULT_GATE_STATUS_CONTEXT) -> bool:
    cleaned = name.strip()
    return not cleaned or (bool(required_status_context) and cleaned.casefold() == required_status_context.strip().casefold()) or (_CODE_MOWER_INTERNAL_CHECK_RE.search(cleaned) is not None)
def _recent_pr_heads(*, gh_path: str, slug: str, default_branch: str, http_timeout: int, skip_fast_forward: bool = False, require_number: bool = False, merged_only: bool = False) -> tuple[list[tuple[str, int | None]] | None, dict[str, Any]]:
    pulls, pulls_detail = _github_api_list(gh_path, f"repos/{slug}/pulls?state={'closed' if merged_only else 'all'}&sort=created&direction=desc&per_page=10", http_timeout=http_timeout)
    if pulls is None: return None, pulls_detail  # noqa: E701
    heads, seen_shas = [], set()
    for pr in pulls:
        if not isinstance(pr, Mapping) or not isinstance(base := pr.get("base"), Mapping) or str(base.get("ref") or "") != default_branch or (merged_only and not pr.get("merged_at")) or (str(pr.get("state") or "") == "closed" and not pr.get("merged_at")): continue  # noqa: E701
        sha = str(pr["head"].get("sha") or "").strip().lower() if isinstance(pr.get("head"), Mapping) else ""
        pr_num = rn if isinstance(rn := pr.get("number"), int) and not isinstance(rn, bool) else None
        if (skip_fast_forward and str(pr.get("merge_commit_sha") or "").strip().lower() == sha) or (require_number and pr_num is None): continue  # noqa: E701
        if _SHA40_RE.fullmatch(sha) and sha not in seen_shas:
            seen_shas.add(sha); heads.append((sha, pr_num))  # noqa: E702
            if len(heads) >= 5: break  # noqa: E701
    return heads, pulls_detail


def _workflow_document(content: str) -> Mapping[str, Any] | None:
    try:
        try: import yaml; doc = yaml.safe_load(content)  # type: ignore[import-untyped]  # noqa: E401,E701,E702
        except ImportError: doc = load_config_text(content)  # noqa: E701
    except Exception: return None  # noqa: E701
    return doc if isinstance(doc, Mapping) else None


def _wf_unconditional_jobs(content: str | Mapping[str, Any], default_branch: str) -> frozenset[str] | None:
    doc = _workflow_document(content) if isinstance(content, str) else content
    if not isinstance(doc, Mapping) or not isinstance(jobs := doc.get("jobs"), Mapping): return None  # noqa: E701
    on_val = doc.get("on") if "on" in doc else doc.get(True)
    if on_val != "pull_request" and not (isinstance(on_val, list) and "pull_request" in on_val):
        if not (isinstance(on_val, Mapping) and "pull_request" in on_val): return None  # noqa: E701
        if (pr := on_val["pull_request"]) is not None and (not isinstance(pr, Mapping) or bool(set(pr) - {"branches", "types"}) or ("branches" in pr and not (isinstance(br := pr["branches"], list) and br and all(isinstance(b, str) and not b.startswith("!") for b in br) and any(b in {default_branch, "**"} or (b == "*" and "/" not in default_branch) for b in br))) or ("types" in pr and not (isinstance(ty := pr["types"], list) and {"opened", "synchronize", "reopened"}.issubset({str(t) for t in ty})))): return None  # noqa: E701
    good, bad = set(), set()
    for jid, cfg in jobs.items():
        if not isinstance(cfg, Mapping) or not (base := str(cfg.get("name") or jid).strip()): continue  # noqa: E701
        (good if ("${{" not in base and not ({"if", "uses", "strategy", "needs", "continue-on-error", "environment"} & set(cfg)) and isinstance(st := cfg.get("steps"), list) and bool(st) and all(isinstance(s, Mapping) and "if" not in s and "continue-on-error" not in s for s in st)) else bad).add(base)
    return frozenset(good - bad) or None


def _discover_local_workflow_ci_checks(
    repo_root: Path, *, default_branch: str, required_status_context: str = DEFAULT_GATE_STATUS_CONTEXT,
) -> tuple[list[str], dict[str, Any]]:
    wf_dir = repo_root / ".github" / "workflows"
    unavailable = {"source": "insufficient_merged_prs", "local_workflows_inspected": False}
    try:
        if wf_dir.parent.is_symlink() or wf_dir.is_symlink():
            return [], unavailable
        entries = sorted(wf_dir.iterdir(), key=lambda p: p.name)
    except FileNotFoundError:
        entries = []
    except OSError:
        return [], unavailable

    def internal(name: str) -> bool:
        return is_code_mower_internal_check(name, required_status_context=required_status_context)

    internal_stems = {"dispatch-lanes", "local-cli-audit", "local-audit-request",
                      "local-audit-publication", "lane-mac-runner", "antigravity-shadow-audit"}
    discovered: set[str] = set()
    has_pr_ci_workflows = False
    for entry in entries:
        if entry.suffix not in {".yml", ".yaml"} or entry.stem in internal_stems or internal(entry.stem):
            continue
        try:
            doc = None if entry.is_symlink() or not entry.is_file() else _workflow_document(entry.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            doc = None
        if doc is None or not isinstance(jobs := doc.get("jobs"), Mapping):
            has_pr_ci_workflows = True  # An unreadable workflow cannot prove absence of CI.
            continue
        triggers = doc.get("on", doc.get(True))
        if triggers == "pull_request" or (isinstance(triggers, (list, Mapping)) and "pull_request" in triggers):
            has_pr_ci_workflows |= any(not isinstance(job, Mapping) or not internal(str(job.get("name") or job_id))
                                       for job_id, job in jobs.items())
        discovered.update(n for n in _wf_unconditional_jobs(doc, default_branch) or () if not internal(n))
    if not discovered and has_pr_ci_workflows:
        return [], {"source": "insufficient_merged_prs", "local_workflows_inspected": True, "local_pr_workflows_present": True}
    names = sorted(discovered)
    return names, {"source": "local_workflows" if names else "zero_ci_workflows",
                   "fallback_reason": "insufficient_merged_prs", "local_workflows_inspected": True,
                   "discovered_check_bindings": dict.fromkeys(names, GITHUB_ACTIONS_APP_ID)}


def discover_passing_ci_checks(*, gh_path: str, slug: str, default_branch: str, http_timeout: int, required_status_context: str = DEFAULT_GATE_STATUS_CONTEXT, repo_root: Path | None = None) -> tuple[list[str] | None, dict[str, Any]]:
    pr_heads, pr_detail = _recent_pr_heads(gh_path=gh_path, slug=slug, default_branch=default_branch, http_timeout=http_timeout, skip_fast_forward=True, require_number=True, merged_only=True)
    if pr_heads is None: return None, pr_detail  # noqa: E701
    if len(pr_heads) < 2:
        if repo_root is not None:
            return _discover_local_workflow_ci_checks(repo_root, default_branch=default_branch, required_status_context=required_status_context)
        return [], {"source": "insufficient_merged_prs"}
    wfs_doc, wfs_detail = _github_api_json(gh_path, f"repos/{slug}/actions/workflows?per_page=100", http_timeout=http_timeout)
    if wfs_doc is None or not isinstance(wfs := wfs_doc.get("workflows"), list): return None, wfs_detail  # noqa: E701
    if isinstance(wt := wfs_doc.get("total_count"), int) and not isinstance(wt, bool) and wt > len(wfs): return None, {**wfs_detail, "truncated": True}  # noqa: E701
    active_wf_paths = {w["id"]: str(w.get("path") or "") for w in wfs if isinstance(w, Mapping) and w.get("state") == "active" and isinstance(w.get("id"), int) and not isinstance(w.get("id"), bool) and str(w.get("path") or "").startswith(".github/workflows/")}
    wf_jobs_cache, qref, per_pr_passing, last_detail = {}, urllib.parse.quote(default_branch, safe=""), [], {}
    for sha, pr_num in pr_heads[:3]:
        wf_payload, last_detail = _github_api_json(gh_path, f"repos/{slug}/actions/runs?head_sha={sha}&event=pull_request&per_page=100", http_timeout=http_timeout)
        if wf_payload is None or not isinstance(wf_runs := wf_payload.get("workflow_runs"), list): return None, last_detail  # noqa: E701
        if isinstance(wf_tot := wf_payload.get("total_count"), int) and not isinstance(wf_tot, bool) and wf_tot > len(wf_runs): return None, {**last_detail, "truncated": True}  # noqa: E701
        pr_suite_jobs: dict[int, frozenset[str]] = {}
        for r in wf_runs:
            if not (isinstance(r, Mapping) and r.get("event") == "pull_request" and (wid := r.get("workflow_id")) in active_wf_paths and isinstance(sid := r.get("check_suite_id"), int) and not isinstance(sid, bool)): continue  # noqa: E701
            if wid not in wf_jobs_cache:
                doc, doc_d = _github_api_json(gh_path, f"repos/{slug}/contents/{urllib.parse.quote(active_wf_paths[wid], safe='/')}?ref={qref}", http_timeout=http_timeout)
                if doc is None and doc_d.get("http_status") != 404: return None, doc_d  # noqa: E701
                try: raw_yml = base64.b64decode(str(doc.get("content") or "")).decode("utf-8") if isinstance(doc, Mapping) and doc.get("encoding") == "base64" else ""  # noqa: E701
                except Exception: raw_yml = ""  # noqa: E701
                wf_jobs_cache[wid] = _wf_unconditional_jobs(raw_yml, default_branch) if raw_yml else None
            if wf_jobs_cache[wid] is not None: pr_suite_jobs[sid] = wf_jobs_cache[wid]  # noqa: E701
        all_runs: list[Any] = []
        for page in range(1, MAX_CHECK_RUN_PAGES + 1):
            payload, last_detail = _github_api_json(gh_path, f"repos/{slug}/commits/{sha}/check-runs?per_page=100&page={page}", http_timeout=http_timeout)
            if payload is None or not isinstance(batch := payload.get("check_runs"), list): return None, last_detail  # noqa: E701
            all_runs.extend(batch)
            if len(batch) < 100 or (isinstance(tc := payload.get("total_count"), int) and not isinstance(tc, bool) and len(all_runs) >= tc): break  # noqa: E701
            if page == MAX_CHECK_RUN_PAGES: return None, {**last_detail, "truncated": True}  # noqa: E701
        latest: dict[str, tuple[tuple[int, str], Mapping[str, Any]]] = {}
        for run in all_runs:
            if not isinstance(run, Mapping) or not isinstance(name := run.get("name"), str) or not name.strip() or is_code_mower_internal_check(name, required_status_context=required_status_context): continue  # noqa: E701
            sid = run["check_suite"].get("id") if isinstance(run.get("check_suite"), Mapping) else None
            if sid not in pr_suite_jobs or name not in pr_suite_jobs[sid] or not (isinstance(run_prs := run.get("pull_requests"), list) and any(isinstance(p, Mapping) and p.get("number") == pr_num for p in run_prs)): continue  # noqa: E701
            rank = (rid if isinstance(rid := run.get("id"), int) and not isinstance(rid, bool) else 0, str(run.get("started_at") or run.get("completed_at") or ""))
            if name not in latest or rank >= latest[name][0]: latest[name] = (rank, run)  # noqa: E701
        if any(str(run.get("status") or "").lower() != "completed" for _r, run in latest.values()): return None, {**last_detail, "incomplete": True}  # noqa: E701
        per_pr_passing.append({(n, aid if isinstance(app := run.get("app"), Mapping) and isinstance(aid := app.get("id"), int) and not isinstance(aid, bool) else GITHUB_ACTIONS_APP_ID) for n, (_r, run) in latest.items() if str(run.get("conclusion") or "").lower() == "success"})
    common = sorted(set.intersection(*per_pr_passing))
    return [n for n, _a in common], {**last_detail, "discovered_check_bindings": dict(common)}
def build_stage1_branch_protection_put(*, bp_config: BranchProtectionConfig, check_contexts: Sequence[str], required_status_context: str = DEFAULT_GATE_STATUS_CONTEXT, target_app_id: int | None = None, check_app_ids: Mapping[str, int] | None = None) -> dict[str, Any]:
    if validate_gate_app_id(target_app_id, label="target_app_id")[1] is not None: raise ValueError(str(validate_gate_app_id(target_app_id, label="target_app_id")[1]))  # noqa: E701
    gate_cf, app_map = required_status_context.strip().casefold(), check_app_ids or {}
    checks = [{"context": ctx, "app_id": app_map.get(ctx, ANY_SOURCE_PATCH_APP_ID)} for ctx in dict.fromkeys(str(c).strip() for c in check_contexts if str(c).strip() and str(c).strip().casefold() != gate_cf)]
    pr_reviews = {"dismiss_stale_reviews": False, "require_code_owner_reviews": False, "required_approving_review_count": bp_config.required_approvals} if bp_config.require_pr else None
    return {"required_status_checks": {"strict": bp_config.strict, "checks": checks}, "enforce_admins": False, "required_pull_request_reviews": pr_reviews, "restrictions": None, "allow_force_pushes": False, "allow_deletions": False}
def _status_matches_gate_publisher(item: Mapping[str, Any], *, gh_path: str, slug: str, http_timeout: int, gate_app_id: int | None, gate_publisher: str | None, app_id_cache: dict[str, int | None]) -> bool:
    if gate_publisher == "__unresolved__": return False  # noqa: E701
    status_app_id = ra if isinstance(ra := item.get("app_id"), int) and not isinstance(ra, bool) else (ao.get("id") if isinstance(ao := item.get("app"), Mapping) and isinstance(ao.get("id"), int) and not isinstance(ao.get("id"), bool) else None)
    login, cloud_logins = str(item["creator"].get("login") or "").strip().lower() if isinstance(item.get("creator"), Mapping) else "", {"code-mower-gate[bot]", "code-mower-cloud-gate[bot]", "code-mower-app[bot]"}
    is_actions = status_app_id == GITHUB_ACTIONS_APP_ID or login in {"github-actions[bot]", "code-mower-actions-gate[bot]"}
    if (gate_publisher == "cloud_app" and (is_actions or "/actions/runs/" in str(item.get("target_url") or ""))) or (gate_publisher == "actions" and login in cloud_logins): return False  # noqa: E701
    if gate_app_id is not None:
        if status_app_id is not None: return status_app_id == gate_app_id  # noqa: E701
        if login.endswith("[bot]") and _APP_SLUG_RE.fullmatch(app_slug := login[:-5]):
            if app_slug not in app_id_cache:
                aid = ad.get("id") if isinstance(ad := _github_api_json(gh_path, f"apps/{app_slug}", http_timeout=http_timeout)[0], Mapping) else None
                app_id_cache[app_slug] = aid if isinstance(aid, int) and not isinstance(aid, bool) else None
            return app_id_cache[app_slug] == gate_app_id
        return False
    return (not is_actions and login in cloud_logins) if gate_publisher == "cloud_app" else is_actions
def _has_passing_gate_on_pr_head(*, gh_path: str, slug: str, default_branch: str, required_status_context: str, http_timeout: int, gate_app_id: int | None = None, gate_publisher: str | None = None) -> tuple[bool, str | None, dict[str, Any] | None]:
    if gate_publisher == "__unresolved__": return False, None, {"reason": "gate_publisher_unresolved"}  # noqa: E701
    heads, pulls_detail = _recent_pr_heads(gh_path=gh_path, slug=slug, default_branch=default_branch, http_timeout=http_timeout)
    if heads is None: return False, None, pulls_detail  # noqa: E701
    ctx_cf, passing_sha, all_writers, app_id_cache = required_status_context.strip().casefold(), None, set(), {}
    for idx, (sha, _pr_num) in enumerate(heads):
        matched, truncated = [], False
        for page in range(1, 4):
            statuses, status_detail = _github_api_list(gh_path, f"repos/{slug}/commits/{sha}/statuses?per_page=100&page={page}", http_timeout=http_timeout)
            if statuses is None: return False, None, status_detail  # noqa: E701
            matched.extend(i for i in statuses if isinstance(i, Mapping) and str(i.get("context") or "").strip().casefold() == ctx_cf)
            if len(statuses) < 100: break  # noqa: E701
            if page == 3: truncated = True  # noqa: E701
        if truncated: return False, None, {"reason": "status_history_truncated", "conflict_sha": sha}  # noqa: E701
        if not matched: continue  # noqa: E701
        writers = {(str(i["creator"].get("login") or "").strip().lower() if isinstance(i.get("creator"), Mapping) else "") or (f"app:{aid}" if isinstance(aid := i.get("app_id"), int) and not isinstance(aid, bool) else "") for i in matched}
        if "" in writers or len(all_writers := all_writers | writers) > 1 or any(not _status_matches_gate_publisher(i, gh_path=gh_path, slug=slug, http_timeout=http_timeout, gate_app_id=gate_app_id, gate_publisher=gate_publisher, app_id_cache=app_id_cache) for i in matched): return False, None, {"reason": "conflicting_gate_writers", "conflict_sha": sha}  # noqa: E701
        if idx == 0 and str(matched[0].get("state") or "").lower() == "success": passing_sha = sha  # noqa: E701
    return (True, passing_sha, None) if passing_sha else (False, None, None)
def _stage1_protection_gaps(protection_payload: Mapping[str, Any], required_checks: Any, contexts: Sequence[str], required_status_context: str | None, bp_config: BranchProtectionConfig, allow_zero_ci: bool = False) -> list[str]:
    pr_ok = (not bp_config.require_pr) or (isinstance(pr_rev := protection_payload.get("required_pull_request_reviews"), Mapping) and int(pr_rev.get("required_approving_review_count") or 0) >= bp_config.required_approvals)
    missing_cfg = [c for c in bp_config.required_checks if c not in contexts] if bp_config.enabled and isinstance(bp_config.required_checks, tuple) else []
    ci_contexts = [c for c in contexts if not is_code_mower_internal_check(c, required_status_context=required_status_context or DEFAULT_GATE_STATUS_CONTEXT)]
    return [*([ "allow_force_pushes is enabled"] if isinstance(afp := protection_payload.get("allow_force_pushes"), Mapping) and afp.get("enabled") is True else []), *(["allow_deletions is enabled"] if isinstance(adl := protection_payload.get("allow_deletions"), Mapping) and adl.get("enabled") is True else []), *(["required_pull_request_reviews does not satisfy policy"] if not pr_ok else []), *(["required_status_checks is missing"] if not isinstance(required_checks, Mapping) else []), *(["required_status_checks.strict is not enabled"] if bp_config.enabled and bp_config.strict and isinstance(required_checks, Mapping) and required_checks.get("strict") is not True else []), *(["no CI status checks are required"] if bp_config.required_checks == "auto" and not ci_contexts and not allow_zero_ci else []), *([f"missing configured check(s): {', '.join(missing_cfg)}"] if missing_cfg else [])]


def validate_gate_app_id(
    value: Any,
    *,
    label: str = "gate_app_id",
    allow_numeric_string: bool = False,
) -> tuple[int | None, str | None]:
    if value is None:
        return None, None
    err = f"invalid {label}: must be a positive GitHub App ID integer other than {GITHUB_ACTIONS_APP_ID} (GitHub Actions)"
    if isinstance(value, bool):
        return None, err
    if isinstance(value, int):
        parsed = value
    elif allow_numeric_string and isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        parsed = int(value.strip())
    else:
        return None, err
    if parsed <= 0 or parsed == GITHUB_ACTIONS_APP_ID:
        return None, err
    return parsed, None


def build_required_status_checks_patch(
    required_checks: Mapping[str, Any],
    *,
    required_status_context: str,
    target_app_id: int | None = None,
    ensure_context: bool = False,
) -> dict[str, Any]:
    strict = required_checks.get("strict")
    if not isinstance(strict, bool):
        raise ValueError("required_status_checks.strict must be a boolean")
    validated_target, target_error = validate_gate_app_id(target_app_id, label="target_app_id")
    if target_error is not None:
        raise ValueError(target_error)
    effective_target = ANY_SOURCE_PATCH_APP_ID if validated_target is None else validated_target
    patched: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, Any]] = set()
    seen_contexts: set[str] = set()
    for check in required_checks.get("checks") or []:
        if isinstance(check, Mapping) and (ctx := str(check.get("context") or "")):
            raw_app_id = check.get("app_id")
            preserved_app_id = ANY_SOURCE_PATCH_APP_ID if raw_app_id is None else raw_app_id
            app_id = effective_target if ctx == required_status_context else preserved_app_id
            pair = (ctx, app_id)
            seen_contexts.add(ctx)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                patched.append({"context": ctx, "app_id": app_id})
    for item in required_checks.get("contexts") or []:
        if (ctx := str(item)) and ctx not in seen_contexts:
            app_id = effective_target if ctx == required_status_context else ANY_SOURCE_PATCH_APP_ID
            seen_contexts.add(ctx)
            seen_pairs.add((ctx, app_id))
            patched.append({"context": ctx, "app_id": app_id})
    if ensure_context:
        if not required_status_context:
            raise ValueError("required_status_context must be non-empty")
        if required_status_context not in seen_contexts:
            patched.append({"context": required_status_context, "app_id": effective_target})
    return {"strict": strict, "checks": patched}


def _verify_required_status_checks(doc: Mapping[str, Any], planned_rsc: Mapping[str, Any]) -> tuple[bool, Any, list[dict[str, Any]]]:
    verified_strict, planned_checks = doc.get("strict"), planned_rsc.get("checks") or []
    verified_bindings = [{"context": str(c["context"]), "app_id": c.get("app_id")} for c in (doc.get("checks") if isinstance(doc.get("checks"), list) else ()) if isinstance(c, Mapping) and c.get("context")]
    return isinstance(verified_strict, bool) and verified_strict == planned_rsc["strict"] and len(verified_bindings) == len(planned_checks) and {(str(b["context"]), b["app_id"]) for b in verified_bindings} == {(str(c["context"]), None if c.get("app_id") == ANY_SOURCE_PATCH_APP_ID else c.get("app_id")) for c in planned_checks}, verified_strict, verified_bindings
def _apply_or_preview_required_status_checks_patch(*, gh_path: str, slug: str, default_branch: str, patch_endpoint: str, required_checks: Any, required_status_context: str, gate_app_id: int | None, adoption: bool, github_app_deadlock: bool, dry_run: bool, http_timeout: int, ensure_context: bool = False, owner_action_kind: str = "branch_protection_gate_binding", extra_detail: Mapping[str, Any] | None = None) -> DoctorCheck:
    target_label = "Any source (app_id: null)" if gate_app_id is None else f"GitHub App {gate_app_id}"
    fix_flag = f"--fix-branch-protection{' --branch-protection-stage gate' if (ensure_context and not (extra_detail or {}).get('gate_verified_sha')) else ''}{f' --gate-app-id {gate_app_id}' if gate_app_id is not None else ''}"
    base_detail: dict[str, Any] = {"repo": slug, "default_branch": default_branch, "patch_endpoint": patch_endpoint, "required_status_context": required_status_context, **(dict(extra_detail) if extra_detail else {})}
    if not isinstance(required_checks, Mapping) or not isinstance(required_checks.get("strict"), bool): return DoctorCheck("github.branch_protection", STATUS_FAIL, f"{slug}@{default_branch} aborted branch protection repair: required_status_checks.strict is missing or not a boolean", detail={**base_detail, "fix_aborted": True, "reason": "required_status_checks_disabled" if not isinstance(required_checks, Mapping) else "strict_mode_unknown"}, remediation=f"Inspect `{patch_endpoint}` to confirm the `strict` setting before patching `{required_status_context}`.")  # noqa: E701
    patch_payload = build_required_status_checks_patch(required_checks, required_status_context=required_status_context, target_app_id=gate_app_id, ensure_context=ensure_context)
    if dry_run:
        st = STATUS_FAIL if (github_app_deadlock or not adoption) else STATUS_WARN
        return DoctorCheck("github.branch_protection", st, f"dry-run: would PATCH {patch_endpoint} to {'add' if ensure_context else 'rebind'} {required_status_context} to {target_label}: {json.dumps(patch_payload, sort_keys=True)}", detail={**base_detail, "dry_run": True, "owner_action": st == STATUS_WARN, "owner_action_kind": owner_action_kind, "planned_patch": patch_payload, "github_app_deadlock": github_app_deadlock}, remediation=f"Rerun with `{fix_flag}` without `--dry-run` to apply PATCH `{patch_endpoint}`.")
    patched, patch_detail = _github_api_patch_json(gh_path, patch_endpoint, payload=patch_payload, http_timeout=http_timeout)
    if patched is None: return DoctorCheck("github.branch_protection", STATUS_FAIL, f"failed to patch {required_status_context} branch protection binding for {slug}@{default_branch}", detail={**base_detail, "fix_attempted": True, "fix_error": patch_detail, "planned_patch": patch_payload}, remediation=f"Ensure `gh auth` has admin permission, then PATCH `{patch_endpoint}` so `{required_status_context}` uses {target_label}.")  # noqa: E701
    verified_doc: Mapping[str, Any] = patched if (isinstance(patched.get("checks"), list) and "strict" in patched) else (ref if isinstance(ref := _github_api_json(gh_path, patch_endpoint, http_timeout=http_timeout)[0], Mapping) else patched)
    ok, verified_strict, verified_bindings = _verify_required_status_checks(verified_doc, patch_payload)
    if ok: return DoctorCheck("github.branch_protection", STATUS_PASS, f"{slug}@{default_branch} added {required_status_context} ({target_label}) to required status checks" if ensure_context else f"{slug}@{default_branch} updated {required_status_context} binding to {target_label}", detail={**base_detail, "fixed": True, "strict": verified_strict, "required_status_contexts": [str(b["context"]) for b in verified_bindings], "required_status_check_count": len(verified_bindings), "required_status_check_bindings": verified_bindings})  # noqa: E701
    return DoctorCheck("github.branch_protection", STATUS_FAIL, f"PATCH succeeded for {slug}@{default_branch} but resulting checks or strict setting did not verify", detail={**base_detail, "fix_attempted": True, "verified": False, "strict": verified_strict, "required_status_check_bindings": verified_bindings, "planned_patch": patch_payload}, remediation=f"Inspect `{patch_endpoint}` and verify `strict` and all required checks match the planned PATCH.")
def _check_conflicting_ruleset(*, gh_path: str, slug: str, default_branch: str, encoded_branch: str, required_status_context: str, gate_app_id: int | None, patch_endpoint: str, http_timeout: int, fix_branch_protection: bool = True) -> DoctorCheck | None:
    rs_list, rs_detail = _github_api_list(gh_path, f"repos/{slug}/rules/branches/{encoded_branch}", http_timeout=http_timeout)
    if rs_list is None and rs_detail.get("http_status") != 404: return DoctorCheck("github.branch_protection", STATUS_FAIL if fix_branch_protection else STATUS_WARN, f"{slug}@{default_branch} could not inspect repository rulesets", detail={"repo": slug, "default_branch": default_branch, "patch_endpoint": patch_endpoint, **({"fix_aborted": True} if fix_branch_protection else {}), "reason": "rulesets_unavailable", **rs_detail}, remediation="Verify token permissions to inspect repository rulesets.")  # noqa: E701
    if any(isinstance(r, Mapping) and r.get("type") == "required_status_checks" and isinstance(p := r.get("parameters"), Mapping) and any(isinstance(c, Mapping) and str(c.get("context") or "") == required_status_context and (c.get("integration_id") == GITHUB_ACTIONS_APP_ID or (gate_app_id is not None and c.get("integration_id") != gate_app_id) or (gate_app_id is None and c.get("integration_id") is not None)) for c in (p.get("required_status_checks") or [])) for r in (rs_list or ())): return DoctorCheck("github.branch_protection", STATUS_FAIL, f"{slug}@{default_branch} active repository ruleset has conflicting {required_status_context} binding", detail={"repo": slug, "default_branch": default_branch, "patch_endpoint": patch_endpoint, **({"fix_aborted": True} if fix_branch_protection else {}), "reason": "conflicting_ruleset"}, remediation=f"Update the active branch ruleset on `{slug}@{default_branch}` to remove or rebind `{required_status_context}`.")  # noqa: E701
    return None


_PENDING_GATE = {"next_stage": "gate", "stage2_ready": False}


def _stage2_guidance(context: str) -> str:
    return (f"Run `code-mower smoke` or open a PR so `{context}` reports a passing status on a PR head, "
            "then rerun `code-mower doctor --fix-branch-protection` to lock Stage 2.")


def _apply_or_preview_stage1_put(*, gh_path: str, slug: str, default_branch: str, protection_endpoint: str, required_status_context: str, gate_app_id: int | None, bp_config: BranchProtectionConfig, adoption: bool, dry_run: bool, http_timeout: int, repo_root: Path | None = None) -> DoctorCheck:
    base_detail: dict[str, Any] = {"repo": slug, "default_branch": default_branch, "put_endpoint": protection_endpoint, "bootstrap_stage": "ci", "required_status_context": required_status_context}
    check_app_ids: Mapping[str, int] | None = None
    if bp_config.required_checks == "auto":
        stage1_contexts, discover_detail = discover_passing_ci_checks(gh_path=gh_path, slug=slug, default_branch=default_branch, http_timeout=http_timeout, required_status_context=required_status_context, repo_root=repo_root)
        if discover_source := discover_detail.get("source"):
            base_detail["discovery_source"] = discover_source
        if stage1_contexts is None or (not stage1_contexts and discover_source != "zero_ci_workflows"):
            reason = ("check_runs_truncated" if discover_detail.get("truncated") else ("check_runs_incomplete" if discover_detail.get("incomplete") else "check_runs_unavailable")) if stage1_contexts is None else "no_passing_ci_checks_discovered"
            return DoctorCheck("github.branch_protection", STATUS_FAIL, f"{slug}@{default_branch} aborted Stage 1 branch protection bootstrap: {reason}", detail={**base_detail, "fix_aborted": True, "reason": reason, **discover_detail}, remediation="Merge at least 2 PRs with passing CI checks first, or configure explicit `branch_protection.required_checks` in `code-mower.yml`.")
        check_app_ids = discover_detail.get("discovered_check_bindings") if isinstance(discover_detail.get("discovered_check_bindings"), Mapping) else None
    else: stage1_contexts = [c for c in bp_config.required_checks if str(c).strip().casefold() != required_status_context.strip().casefold()]  # noqa: E701
    put_payload, fix_flag = build_stage1_branch_protection_put(bp_config=bp_config, check_contexts=stage1_contexts, required_status_context=required_status_context, target_app_id=gate_app_id, check_app_ids=check_app_ids), "--fix-branch-protection --branch-protection-stage ci"
    if dry_run: return DoctorCheck("github.branch_protection", st := STATUS_WARN if adoption else STATUS_FAIL, f"dry-run: would PUT {protection_endpoint} (stage=ci): {json.dumps(put_payload, sort_keys=True)}", detail={**base_detail, "dry_run": True, "owner_action": st == STATUS_WARN, "owner_action_kind": "branch_protection_bootstrap", "discovered_checks": stage1_contexts, "planned_put": put_payload}, remediation=f"Rerun with `{fix_flag}` without `--dry-run` to apply PUT `{protection_endpoint}`.")  # noqa: E701
    (recheck_payload, recheck_detail), (recheck_rules, recheck_rules_d) = _github_api_json(gh_path, protection_endpoint, http_timeout=http_timeout), _github_api_list(gh_path, f"repos/{slug}/rules/branches/{urllib.parse.quote(default_branch, safe='')}", http_timeout=http_timeout)
    if recheck_payload is not None or recheck_detail.get("http_status") != 404 or (recheck_rules is None and recheck_rules_d.get("http_status") != 404) or any(isinstance(r, Mapping) for r in (recheck_rules or ())): return DoctorCheck("github.branch_protection", STATUS_FAIL, f"{slug}@{default_branch} aborted Stage 1 bootstrap: branch protection state changed during discovery", detail={**base_detail, "fix_aborted": True, "reason": "protection_state_changed", **recheck_detail}, remediation="Re-run `code-mower doctor --fix-branch-protection --dry-run` to inspect current branch protection.")  # noqa: E701
    put_resp, put_detail = _github_api_put_json(gh_path, protection_endpoint, payload=put_payload, http_timeout=http_timeout)
    if put_resp is None: return DoctorCheck("github.branch_protection", STATUS_FAIL, f"failed to bootstrap Stage 1 branch protection for {slug}@{default_branch}", detail={**base_detail, "fix_attempted": True, "fix_error": put_detail, "planned_put": put_payload}, remediation=f"Ensure `gh auth` has admin permission, then rerun `{fix_flag}`.")  # noqa: E701
    verified_doc: Mapping[str, Any] = put_resp if (isinstance(put_resp.get("required_status_checks"), Mapping) and isinstance(put_resp.get("allow_force_pushes"), Mapping)) else (ref if isinstance(ref := _github_api_json(gh_path, protection_endpoint, http_timeout=http_timeout)[0], Mapping) else put_resp)
    rsc_ok, verified_strict, verified_bindings = _verify_required_status_checks(vrsc, put_payload["required_status_checks"]) if isinstance(vrsc := verified_doc.get("required_status_checks"), Mapping) else (False, None, [])
    if base_detail.get("discovery_source") == "zero_ci_workflows" and isinstance(vrsc, Mapping):
        rsc_ok = rsc_ok and vrsc.get("checks") == [] and not vrsc.get("contexts")
    afp, adl, pr_reviews = verified_doc.get("allow_force_pushes"), verified_doc.get("allow_deletions"), verified_doc.get("required_pull_request_reviews")
    if rsc_ok and isinstance(afp, Mapping) and afp.get("enabled") is False and isinstance(adl, Mapping) and adl.get("enabled") is False and ((isinstance(pr_reviews, Mapping) and pr_reviews.get("required_approving_review_count") == bp_config.required_approvals) if bp_config.require_pr else (pr_reviews is None)):
        gate_req = bool(required_status_context) and any(str(b["context"]) == required_status_context for b in verified_bindings)
        pending = bool(required_status_context) and not gate_req
        summary = f"branch protection ({len(verified_bindings)} CI check(s))" if verified_bindings else "baseline protection (0 CI checks)"
        return DoctorCheck(
            "github.branch_protection", STATUS_WARN if pending else STATUS_PASS,
            f"{slug}@{default_branch} bootstrapped Stage 1 {summary}",
            detail={**base_detail, **(_PENDING_GATE if pending else {}), "fixed": True, "strict": verified_strict,
                    "discovered_checks": stage1_contexts, "promotion_todo": adoption and pending,
                    "required_status_contexts": [str(b["context"]) for b in verified_bindings],
                    "required_status_check_count": len(verified_bindings), "required_status_check_bindings": verified_bindings},
            remediation=_stage2_guidance(required_status_context) if pending else None,
        )
    return DoctorCheck("github.branch_protection", STATUS_FAIL, f"PUT succeeded for {slug}@{default_branch} but resulting branch protection did not verify", detail={**base_detail, "fix_attempted": True, "verified": False, "strict": verified_strict, "required_status_check_bindings": verified_bindings, "planned_put": put_payload}, remediation=f"Inspect `{protection_endpoint}` and verify required checks, PR reviews, force pushes, and deletions match the planned PUT.")


def check_branch_protection(
    *,
    gh_path: str,
    slug: str,
    default_branch: str,
    http_timeout: int,
    required_status_context: str | None = None,
    adoption: bool = False,
    github_app_configured: bool = False,
    github_app_secrets_present: bool = False,
    gate_app_id: int | None = None,
    fix_branch_protection: bool = False,
    dry_run: bool = False,
    branch_protection_stage: str = "auto",
    branch_protection_config: BranchProtectionConfig | None = None,
    gate_publisher: str | None = None,
    repo_root: Path | None = None,
) -> DoctorCheck:
    validated_gate_app_id, gate_app_id_error = validate_gate_app_id(gate_app_id)
    if gate_app_id_error is not None:
        return DoctorCheck(
            name="github.branch_protection",
            status=STATUS_FAIL,
            message=f"{slug}@{default_branch} aborted branch protection check: {gate_app_id_error}",
            detail={
                "repo": slug,
                "default_branch": default_branch,
                "invalid_gate_app_id": True,
                "fix_aborted": bool(fix_branch_protection),
            },
            remediation=(
                f"Pass a positive GitHub App ID other than {GITHUB_ACTIONS_APP_ID}, "
                "or omit `gate_app_id` to allow Any source."
            ),
        )
    if not isinstance(branch_protection_stage, str) or branch_protection_stage not in ALLOWED_BRANCH_PROTECTION_STAGES: return DoctorCheck("github.branch_protection", STATUS_FAIL, f"{slug}@{default_branch} aborted branch protection check: invalid branch_protection_stage", detail={"repo": slug, "default_branch": default_branch, "invalid_branch_protection_stage": True, "fix_aborted": bool(fix_branch_protection)}, remediation=f"Pass --branch-protection-stage with one of: {', '.join(ALLOWED_BRANCH_PROTECTION_STAGES)}.")  # noqa: E701
    bp_config = branch_protection_config if branch_protection_config is not None else BranchProtectionConfig()
    gate_app_id = validated_gate_app_id
    github_app_configured = bool(github_app_configured or gate_app_id is not None)
    if (fix_branch_protection or gate_app_id is not None) and not (required_status_context or "").strip():
        required_status_context = DEFAULT_GATE_STATUS_CONTEXT
    encoded_branch = urllib.parse.quote(default_branch, safe="")
    protection_endpoint = f"repos/{slug}/branches/{encoded_branch}/protection"
    protection_payload, protection_detail = _github_api_json(gh_path, protection_endpoint, http_timeout=http_timeout)
    if protection_payload is None:
        if protection_detail.get("http_status") == 404:
            rules, rules_detail = _github_api_list(gh_path, f"repos/{slug}/rules/branches/{encoded_branch}", http_timeout=http_timeout)
            if rules is None and rules_detail.get("http_status") != 404: return DoctorCheck("github.branch_protection", STATUS_FAIL if fix_branch_protection else STATUS_WARN, f"could not confirm repository rulesets for {slug}@{default_branch}", detail={"repo": slug, "default_branch": default_branch, **({"fix_aborted": True} if fix_branch_protection else {}), **rules_detail}, remediation="Verify token permissions to inspect repository rulesets before mutating branch protection.")  # noqa: E701
            if active_rules := [r for r in (rules or ()) if isinstance(r, Mapping)]:
                rsc_params = [r["parameters"] for r in active_rules if r.get("type") == "required_status_checks" and isinstance(r.get("parameters"), Mapping)]
                rs_checks = [c for p in rsc_params for c in (p.get("required_status_checks") or []) if isinstance(c, Mapping) and c.get("context")]
                rs_ctxs, rs_bad_gate = list(dict.fromkeys(str(c["context"]) for c in rs_checks)), bool(required_status_context) and any(str(c["context"]) == required_status_context and (c.get("integration_id") == GITHUB_ACTIONS_APP_ID or (gate_app_id is not None and c.get("integration_id") != gate_app_id) or (gate_app_id is None and c.get("integration_id") is not None)) for c in rs_checks)
                rs_gaps = [*([ "non_fast_forward rule is missing"] if not any(r.get("type") == "non_fast_forward" for r in active_rules) else []), *(["deletion rule is missing"] if not any(r.get("type") == "deletion" for r in active_rules) else []), *(["pull_request rule does not satisfy policy"] if bp_config.require_pr and not any(r.get("type") == "pull_request" and isinstance(p := r.get("parameters"), Mapping) and int(p.get("required_approving_review_count") or 0) >= bp_config.required_approvals for r in active_rules) else []), *(["required_status_checks rule is missing"] if not rsc_params else []), *(["strict_required_status_checks_policy is not enabled"] if bp_config.strict and not any(p.get("strict_required_status_checks_policy") is True for p in rsc_params) else []), *(["no CI status checks are required"] if bp_config.required_checks == "auto" and not [c for c in rs_ctxs if not is_code_mower_internal_check(c, required_status_context=required_status_context or DEFAULT_GATE_STATUS_CONTEXT)] else []), *([f"missing configured check(s): {', '.join(m)}"] if isinstance(bp_config.required_checks, tuple) and (m := [c for c in bp_config.required_checks if c not in rs_ctxs]) else []), *([f"{required_status_context} is not required by ruleset"] if bp_config.require_gate == "gate" and required_status_context and required_status_context not in rs_ctxs else [])] if bp_config.enabled else []
                return DoctorCheck("github.branch_protection", STATUS_FAIL if (fix_branch_protection or rs_bad_gate or rs_gaps) else (STATUS_PASS if (not required_status_context or required_status_context in rs_ctxs) else STATUS_WARN), f"{slug}@{default_branch} repository ruleset issue(s): {'; '.join([*([f'{required_status_context} has invalid publisher binding'] if rs_bad_gate else []), *rs_gaps])}" if (rs_bad_gate or rs_gaps) else f"{slug}@{default_branch} is protected by repository rulesets", detail={"repo": slug, "default_branch": default_branch, "protection_source": "ruleset", "active_rule_count": len(active_rules), **({"fix_aborted": True, "reason": "ruleset_protected"} if fix_branch_protection else {}), **({"stage1_gaps": rs_gaps} if rs_gaps else {}), **({"github_app_deadlock": True} if rs_bad_gate else {})}, remediation=f"Manage `{slug}@{default_branch}` protection via its active repository ruleset instead of layering classic branch protection.")
        if fix_branch_protection and protection_detail.get("http_status") == 404:
            if branch_protection_stage in {"auto", "ci"}: return _apply_or_preview_stage1_put(gh_path=gh_path, slug=slug, default_branch=default_branch, protection_endpoint=protection_endpoint, required_status_context=required_status_context or DEFAULT_GATE_STATUS_CONTEXT, gate_app_id=gate_app_id, bp_config=bp_config, adoption=adoption, dry_run=dry_run, http_timeout=http_timeout, repo_root=repo_root)  # noqa: E701
            return DoctorCheck("github.branch_protection", STATUS_FAIL, f"{slug}@{default_branch} is unprotected (HTTP 404); cannot run Stage 2 (gate) before Stage 1 (ci)", detail={"repo": slug, "default_branch": default_branch, "fix_aborted": True, "reason": "branch_unprotected", **protection_detail}, remediation=f"Run `code-mower doctor --repo {slug} --fix-branch-protection --branch-protection-stage ci` (or `auto`) first to bootstrap Stage 1 branch protection.")
        return DoctorCheck(
            name="github.branch_protection",
            status=STATUS_FAIL if (fix_branch_protection or (bp_config.enabled and protection_detail.get("http_status") == 404 and not adoption)) else STATUS_WARN,
            message=f"could not confirm branch protection for {slug}@{default_branch}",
            detail={"repo": slug, "default_branch": default_branch, **({"fix_aborted": True} if fix_branch_protection else {}), **({"branch_protection_enabled": True} if bp_config.enabled else {}), **protection_detail},
            remediation=f"Run `code-mower doctor --repo {slug} --fix-branch-protection --dry-run` to bootstrap Stage 1 branch protection." if (bp_config.enabled and protection_detail.get("http_status") == 404) else "Before enabling autonomous merge, protect the default branch and make required checks explicit.",
        )

    required_checks = protection_payload.get("required_status_checks")
    force_push_enabled = isinstance(afp := protection_payload.get("allow_force_pushes"), Mapping) and afp.get("enabled") is True
    contexts: list[str] = []
    check_bindings: list[dict[str, object]] = []
    if isinstance(required_checks, Mapping):
        raw_contexts = required_checks.get("contexts")
        if isinstance(raw_contexts, list):
            contexts.extend(str(item) for item in raw_contexts)
        raw_checks = required_checks.get("checks")
        if isinstance(raw_checks, list):
            for check in raw_checks:
                if isinstance(check, Mapping) and check.get("context"):
                    context = str(check["context"])
                    contexts.append(context)
                    check_bindings.append(
                        {"context": context, "app_id": check.get("app_id")}
                    )
    contexts = list(dict.fromkeys(contexts))
    patch_endpoint = f"repos/{slug}/branches/{encoded_branch}/protection/required_status_checks"
    allow_zero_ci = False
    if bp_config.enabled or (fix_branch_protection and (branch_protection_stage == "ci" or (branch_protection_stage == "auto" and not (required_status_context and required_status_context in contexts)))):
        context = required_status_context or DEFAULT_GATE_STATUS_CONTEXT
        if repo_root is not None and bp_config.required_checks == "auto" and all(
            is_code_mower_internal_check(c, required_status_context=context) for c in contexts
        ):
            _, local = _discover_local_workflow_ci_checks(repo_root, default_branch=default_branch, required_status_context=context)
            allow_zero_ci = local.get("source") == "zero_ci_workflows"
        if gaps := _stage1_protection_gaps(protection_payload, required_checks, contexts, required_status_context, bp_config, allow_zero_ci=allow_zero_ci):
            return DoctorCheck("github.branch_protection", STATUS_FAIL, f"{slug}@{default_branch} existing branch protection has Stage 1 gaps: {'; '.join(gaps)}", detail={"repo": slug, "default_branch": default_branch, "bootstrap_stage": "ci", "already_protected": True, **({"fix_aborted": True} if fix_branch_protection else {}), **({"branch_protection_enabled": True} if bp_config.enabled else {}), **({"allow_force_pushes": True} if force_push_enabled else {}), "stage1_gaps": gaps}, remediation=f"Update `{slug}@{default_branch}` branch protection settings to close Stage 1 gaps without overwriting existing rules.")
        if fix_branch_protection and branch_protection_stage == "ci" and required_status_context not in contexts:
            return DoctorCheck(
                "github.branch_protection", STATUS_WARN, f"{slug}@{default_branch} already has Stage 1 branch protection",
                detail={**_PENDING_GATE, "repo": slug, "default_branch": default_branch, "bootstrap_stage": "ci",
                        "already_protected": True, "promotion_todo": adoption, "required_status_check_count": len(contexts),
                        "required_status_contexts": contexts, "required_status_context": context},
                remediation=_stage2_guidance(context),
            )
    gate_bindings = [b for b in check_bindings if b.get("context") == required_status_context]
    wrong_gate_bindings = [
        binding
        for binding in gate_bindings
        if binding.get("app_id") == GITHUB_ACTIONS_APP_ID
        or (gate_app_id is None and binding.get("app_id") is not None)
        or (gate_app_id is not None and binding.get("app_id") != gate_app_id)
    ]
    if required_status_context and gate_app_id is not None and required_status_context in contexts and not gate_bindings:
        wrong_gate_bindings.append({"context": required_status_context, "app_id": None})
    if required_status_context and wrong_gate_bindings:
        app_ids = sorted({str(b.get("app_id")) for b in wrong_gate_bindings if b.get("app_id") is not None})
        actions_locked = str(GITHUB_ACTIONS_APP_ID) in app_ids
        github_app_deadlock = actions_locked and github_app_configured
        source_description = "GitHub Actions" if actions_locked else ("a specific GitHub App" if app_ids else "Any source")
        expected_label = "Any source" if gate_app_id is None else f"GitHub App {gate_app_id}"
        fix_flag = f"--fix-branch-protection --gate-app-id {gate_app_id}" if gate_app_id is not None else "--fix-branch-protection"
        if fix_branch_protection and branch_protection_stage != "ci" and isinstance(required_checks, Mapping):
            if rs_err := _check_conflicting_ruleset(gh_path=gh_path, slug=slug, default_branch=default_branch, encoded_branch=encoded_branch, required_status_context=required_status_context, gate_app_id=gate_app_id, patch_endpoint=patch_endpoint, http_timeout=http_timeout): return rs_err  # noqa: E701
            rebind_rsc = required_checks
            if not dry_run:
                fp, fd = _github_api_json(gh_path, protection_endpoint, http_timeout=http_timeout)
                rebind_rsc = fp.get("required_status_checks") if isinstance(fp, Mapping) else None
                rctxs = [*(str(c.get("context") or "") for c in (rebind_rsc.get("checks") or []) if isinstance(c, Mapping)), *(str(c) for c in (rebind_rsc.get("contexts") or []))] if isinstance(rebind_rsc, Mapping) else []
                r_gate = [c for c in (rebind_rsc.get("checks") or []) if isinstance(c, Mapping) and str(c.get("context") or "") == required_status_context] if isinstance(rebind_rsc, Mapping) else []
                same_gate = {(str(c.get("context") or ""), c.get("app_id")) for c in r_gate} == {(str(b.get("context") or ""), b.get("app_id")) for b in gate_bindings}
                rgaps = _stage1_protection_gaps(fp, rebind_rsc, rctxs, required_status_context, bp_config, allow_zero_ci=allow_zero_ci) if (bp_config.enabled and isinstance(fp, Mapping)) else []
                if not isinstance(rebind_rsc, Mapping) or required_status_context not in rctxs or not same_gate or rgaps: return DoctorCheck("github.branch_protection", STATUS_FAIL, f"{slug}@{default_branch} aborted gate rebind: {required_status_context} binding or protection changed during refresh", detail={"repo": slug, "default_branch": default_branch, "patch_endpoint": patch_endpoint, "fix_aborted": True, "reason": "required_status_checks_changed", **({"stage1_gaps": rgaps} if rgaps else {}), **fd}, remediation=f"Inspect `{protection_endpoint}` and rerun `--fix-branch-protection`.")  # noqa: E701
            return _apply_or_preview_required_status_checks_patch(gh_path=gh_path, slug=slug, default_branch=default_branch, patch_endpoint=patch_endpoint, required_checks=rebind_rsc, required_status_context=required_status_context, gate_app_id=gate_app_id, adoption=adoption, github_app_deadlock=github_app_deadlock, dry_run=dry_run, http_timeout=http_timeout, ensure_context=False, owner_action_kind="branch_protection_gate_binding")

        status = STATUS_FAIL if github_app_deadlock else (STATUS_WARN if adoption else STATUS_FAIL)
        promotion_todo = adoption and not github_app_deadlock
        message = (
            f"{slug}@{default_branch} locks {required_status_context} to GitHub Actions (app_id={GITHUB_ACTIONS_APP_ID}), deadlocking commit statuses posted by the configured GitHub App"
            if github_app_deadlock
            else f"{slug}@{default_branch} requires {required_status_context} from {source_description} instead of {expected_label}"
        )
        if gate_app_id is not None:
            remediation = (
                f"`app_id={GITHUB_ACTIONS_APP_ID}` deadlocks commit statuses posted by the GitHub App; bind `{required_status_context}` to GitHub App {gate_app_id} (`app_id: {gate_app_id}`). Run `code-mower doctor --adoption --repo {slug} {fix_flag}` or PATCH `{patch_endpoint}`."
                if github_app_deadlock
                else f"Rebind `{required_status_context}` in branch protection to GitHub App {gate_app_id} (`app_id: {gate_app_id}`), not {source_description}. Run `code-mower doctor --adoption --repo {slug} {fix_flag}` or PATCH `{patch_endpoint}`."
            )
        else:
            remediation = (
                f"`app_id={GITHUB_ACTIONS_APP_ID}` deadlocks commit statuses posted by the GitHub App; `{required_status_context}` requires Any source (`app_id: null`) or the exact Gate App ID. Run `code-mower doctor --adoption --repo {slug} {fix_flag}` or PATCH `{patch_endpoint}`."
                if github_app_deadlock
                else (
                    f"GitHub App secrets are present on {slug}; if the deployed gate uses the GitHub App, `app_id={GITHUB_ACTIONS_APP_ID}` will deadlock merges. Rebind `{required_status_context}` to Any source (`app_id: null`) with `code-mower doctor --adoption --repo {slug} {fix_flag}` or PATCH `{patch_endpoint}`."
                    if actions_locked and github_app_secrets_present
                    else f"Rebind `{required_status_context}` in branch protection to Any source, not {source_description}. In the API response, the `checks[]` entry for `{required_status_context}` should have `app_id: null`; `app_id: 15368` means GitHub is evaluating the Actions job check-run instead of the Code Mower commit status."
                )
            )
        return DoctorCheck(
            name="github.branch_protection",
            status=status,
            message=message,
            detail={
                "repo": slug,
                "default_branch": default_branch,
                "patch_endpoint": patch_endpoint,
                "promotion_todo": promotion_todo,
                "promotion_todo_kind": "branch_protection_gate_binding",
                "owner_action_kind": "branch_protection_gate_binding",
                "github_app_configured": github_app_configured,
                "github_app_secrets_present": github_app_secrets_present,
                "github_app_deadlock": github_app_deadlock,
                "required_status_context": required_status_context,
                "required_status_contexts": contexts,
                "required_status_check_count": len(contexts),
                "required_status_check_bindings": check_bindings,
            },
            remediation=remediation,
        )
    if required_status_context and (rs_err := _check_conflicting_ruleset(gh_path=gh_path, slug=slug, default_branch=default_branch, encoded_branch=encoded_branch, required_status_context=required_status_context, gate_app_id=gate_app_id, patch_endpoint=patch_endpoint, http_timeout=http_timeout, fix_branch_protection=fix_branch_protection)):
        if rs_err.status == STATUS_FAIL or not (required_status_context not in contexts and bp_config.enabled and bp_config.require_gate == "gate" and not adoption): return rs_err  # noqa: E701
    if required_status_context and required_status_context not in contexts:
        expected_source = (
            f"GitHub App {gate_app_id} (`app_id: {gate_app_id}`)"
            if gate_app_id is not None
            else "Any source"
        )
        if fix_branch_protection:
            verified_sha: str | None = None
            target_required_checks = required_checks
            if branch_protection_stage == "auto":
                gate_passed, verified_sha, probe_err = _has_passing_gate_on_pr_head(gh_path=gh_path, slug=slug, default_branch=default_branch, required_status_context=required_status_context, http_timeout=http_timeout, gate_app_id=gate_app_id, gate_publisher=gate_publisher)
                if not gate_passed:
                    return DoctorCheck("github.branch_protection", STATUS_FAIL, f"{slug}@{default_branch} does not require {required_status_context} (aborted --fix-branch-protection: gate has not yet passed on a recent PR head)", detail={**_PENDING_GATE, "repo": slug, "default_branch": default_branch, "patch_endpoint": patch_endpoint, "promotion_todo": False, "promotion_todo_kind": "branch_protection_gate_requirement", "owner_action_kind": "branch_protection_gate_requirement", "fix_aborted": True, "reason": "gate_probe_failed" if probe_err else "gate_not_yet_passed", "required_status_context": required_status_context, "required_status_check_count": len(contexts), "required_status_contexts": contexts, **(probe_err or {})}, remediation=(
                        f"{_stage2_guidance(required_status_context)} Pass `--gate-app-id` for a custom gate GitHub App. "
                        f"Use `--branch-protection-stage gate` to require `{required_status_context}` immediately from {expected_source}."
                    ))
            if not dry_run:
                if branch_protection_stage == "auto" and (rs_err2 := _check_conflicting_ruleset(gh_path=gh_path, slug=slug, default_branch=default_branch, encoded_branch=encoded_branch, required_status_context=required_status_context, gate_app_id=gate_app_id, patch_endpoint=patch_endpoint, http_timeout=http_timeout)): return rs_err2  # noqa: E701
                fresh_prot, fresh_detail = _github_api_json(gh_path, protection_endpoint, http_timeout=http_timeout)
                fresh_rsc = fresh_prot.get("required_status_checks") if isinstance(fresh_prot, Mapping) else None
                fresh_ctxs = list(dict.fromkeys([*(str(c.get("context") or "") for c in (fresh_rsc.get("checks") or []) if isinstance(c, Mapping) and c.get("context")), *(str(c) for c in (fresh_rsc.get("contexts") or []) if c)])) if isinstance(fresh_rsc, Mapping) else []
                fresh_gaps = _stage1_protection_gaps(fresh_prot, fresh_rsc, fresh_ctxs, required_status_context, bp_config, allow_zero_ci=allow_zero_ci) if (isinstance(fresh_prot, Mapping) and (bp_config.enabled or branch_protection_stage == "auto")) else ([] if isinstance(fresh_prot, Mapping) else ["protection unavailable"])
                if not isinstance(fresh_rsc, Mapping) or required_status_context in fresh_ctxs or fresh_gaps: return DoctorCheck("github.branch_protection", STATUS_FAIL, f"{slug}@{default_branch} aborted Stage 2 patch: branch protection changed during probe", detail={"repo": slug, "default_branch": default_branch, "patch_endpoint": patch_endpoint, "fix_aborted": True, "reason": "required_status_checks_changed", **({"stage1_gaps": fresh_gaps} if fresh_gaps else {}), **fresh_detail}, remediation=f"Inspect `{protection_endpoint}` and rerun `--fix-branch-protection`.")  # noqa: E701
                target_required_checks = fresh_rsc
            return _apply_or_preview_required_status_checks_patch(gh_path=gh_path, slug=slug, default_branch=default_branch, patch_endpoint=patch_endpoint, required_checks=target_required_checks, required_status_context=required_status_context, gate_app_id=gate_app_id, adoption=adoption, github_app_deadlock=False, dry_run=dry_run, http_timeout=http_timeout, ensure_context=True, owner_action_kind="branch_protection_gate_requirement", extra_detail={"bootstrap_stage": "gate", **({"gate_verified_sha": verified_sha} if verified_sha else {})})
        return DoctorCheck(
            name="github.branch_protection",
            status=STATUS_FAIL if (bp_config.enabled and bp_config.require_gate == "gate" and not adoption) else STATUS_WARN,
            message=f"{slug}@{default_branch} does not require {required_status_context}",
            detail={
                "repo": slug,
                "default_branch": default_branch,
                "patch_endpoint": patch_endpoint,
                **_PENDING_GATE,
                "promotion_todo": adoption,
                "promotion_todo_kind": "branch_protection_gate_requirement",
                "owner_action_kind": "branch_protection_gate_requirement",
                "required_status_context": required_status_context,
                "required_status_check_count": len(contexts),
                "required_status_contexts": contexts,
            },
            remediation=(
                f"{_stage2_guidance(required_status_context)} "
                "Require the generated Code Mower gate status before enabling "
                "unattended merge. Inspect existing checks with "
                f"`gh api {patch_endpoint}`, "
                "then PATCH that endpoint with all existing contexts plus "
                f"`{required_status_context}` from {expected_source}."
            ),
        )
    return DoctorCheck(
        name="github.branch_protection",
        status=STATUS_PASS,
        message=(
            f"{slug}@{default_branch} requires {required_status_context}"
            if required_status_context
            else f"{slug}@{default_branch} branch protection is inspectable"
        ),
        detail={
            "repo": slug,
            "default_branch": default_branch,
            "required_status_check_count": len(contexts),
            "required_status_contexts": contexts,
            "required_status_check_bindings": check_bindings,
        },
    )
