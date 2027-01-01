"""Registry and thin Observe-only adapters for the 8 locked v4.2.0 MCP tools."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
from typing import Any, Callable

OBSERVE_READ_ONLY_ANNOTATIONS: dict[str, bool] = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
OBSERVE_OPEN_WORLD_ANNOTATIONS: dict[str, bool] = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
_S = lambda d: {"type": "string", "description": d}  # noqa: E731
_SL = lambda d: {"type": "array", "items": {"type": "string"}, "description": d}  # noqa: E731
_REPOS = {"description": "Optional owner/repo slug, comma-separated slugs, or list of slugs.", "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]}


def _obs_tool(name: str, desc: str, props: dict[str, Any], req: tuple[str, ...] = (), *, open_world: bool = False) -> dict[str, Any]:
    annotations = OBSERVE_OPEN_WORLD_ANNOTATIONS if open_world else OBSERVE_READ_ONLY_ANNOTATIONS
    return {"name": name, "description": desc, "inputSchema": {"type": "object", "additionalProperties": False, "properties": props, **({"required": list(req)} if req else {})}, "annotations": dict(annotations)}


MOWER_CONTEXT_TOOL = _obs_tool("mower_context", "Read-only active repo context: branch, base ref, resolved policy, verified builder provenance, and eligible reviewers.", {"repo": _S("Optional owner/repo slug."), "workspace_root": _S("Optional absolute non-symlink git workspace path."), "base_ref": _S("Optional base ref override."), "declared_builder": _S("Optional advisory builder vendor hint."), "pr_labels": _SL("Optional PR labels for provenance check."), "pr_assignees": _SL("Optional PR assignee logins for provenance check.")})
MOWER_NEEDS_YOU_TOOL = _obs_tool("mower_needs_you", "Read-only owner action queue across fleet repos with passive next_action links and exact-HEAD P0-P2 blockers sorted first.", {"repos": _REPOS}, open_world=True)
MOWER_FLEET_PRS_TOOL = _obs_tool("mower_fleet_prs", "Read-only cross-repo open PR readiness summary rejecting or marking stale-HEAD evidence superseded.", {"repos": _REPOS}, open_world=True)
MOWER_PR_STATUS_TOOL = _obs_tool("mower_pr_status", "Read-only exact-HEAD gate state, lane verdicts, sorted P0-P2 blockers, and passive next_action link for a PR.", {"repo": _S("Optional owner/repo slug (resolved from workspace if omitted)."), "pr": {"type": "integer", "minimum": 1, "description": "Positive PR number."}, "head_sha": _S("Optional 40-char lowercase hex head SHA."), "workspace_root": _S("Optional workspace path to resolve repo when omitted.")}, ("pr",), open_world=True)
MOWER_CHECK_OVERLAP_TOOL = _obs_tool("mower_check_overlap", "Advisory read-only path collision check across registered clones, git worktrees, branches, and open PRs.", {"repo": _S("Optional owner/repo slug."), "workspace_root": _S("Optional absolute non-symlink git workspace path."), "mode": {"type": "string", "enum": ["planned", "working_tree", "branch", "auto"], "description": "Target path discovery mode (default auto)."}, "paths": _SL("Optional explicit relative paths or dir prefixes."), "base_ref": _S("Optional base ref."), "branch": _S("Optional branch ref to diff instead of HEAD.")}, open_world=True)
MOWER_WORK_IN_PROGRESS_TOOL = _obs_tool("mower_work_in_progress", "Advisory read-only cross-repo WIP summary across registered clones, worktrees, active branches, and open PRs.", {"repo": _S("Optional single owner/repo slug."), "repos": _REPOS, "workspace_root": _S("Optional absolute non-symlink git workspace path.")}, open_world=True)
MOWER_FLEET_HEALTH_TOOL = _obs_tool("mower_fleet_health", "Strictly passive read-only fleet health summary (skip_smoke=True; never runs live smoke tests).", {}, open_world=True)
MOWER_INSIGHTS_TOOL = _obs_tool("mower_insights", "Read-only 30-day live gate evaluation metrics excluding historical_replay and raw blocking-rate ranking.", {"window_days": {"type": "integer", "minimum": 1, "maximum": 365, "description": "Lookback window in days (1-365, default 30)."}})
MOWER_AGENT_INBOX_TOOL = _obs_tool("mower_agent_inbox", "Read-only list of code_mower.agentRequest.v1 items filtered by agent_id/vendor_family, repo, and lifecycle state (schema 1.1).", {"agent_id": _S("Optional logical agent_id or canonical vendor_family filter."), "repo": _S("Optional owner/repo slug (defaults to fleet repos)."), "state": _S("Optional lifecycle state filter (default open; supports all, open, requested, acknowledged, in_progress, responded, needs_owner, resolved, declined, superseded, cancelled)."), "cursor": _S("Optional opaque pagination cursor returned by pagination.next_cursor."), "max_threads_per_repo": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Optional max threads scanned per repo in one call (1-100, default 50)."}}, open_world=True)
MOWER_REQUEST_STATUS_TOOL = _obs_tool("mower_request_status", "Read-only lifecycle reconstruction, ack/response trail, anomalies, identity_assurance, and exact-HEAD validity for a GitHub Issue or PR (schema 1.1).", {"repo": _S("Optional owner/repo slug (resolved from workspace if omitted)."), "number": {"type": "integer", "minimum": 1, "description": "Positive GitHub Issue or PR number."}, "request_id": _S("Optional request_id to filter on the thread."), "workspace_root": _S("Optional workspace path to resolve repo when omitted.")}, ("number",), open_world=True)
OBSERVE_TOOLS: tuple[dict[str, Any], ...] = (MOWER_CONTEXT_TOOL, MOWER_NEEDS_YOU_TOOL, MOWER_FLEET_PRS_TOOL, MOWER_PR_STATUS_TOOL, MOWER_CHECK_OVERLAP_TOOL, MOWER_WORK_IN_PROGRESS_TOOL, MOWER_FLEET_HEALTH_TOOL, MOWER_INSIGHTS_TOOL, MOWER_AGENT_INBOX_TOOL, MOWER_REQUEST_STATUS_TOOL)


def _bad_input(message: str) -> Any:
    from . import mcp_server
    raise mcp_server.VerdictLookupError("INVALID_INPUT", mcp_server._sanitize_text(message, max_chars=160) or "invalid input")
def _opt_str(args: Mapping[str, Any], key: str) -> str | None:
    return None if key not in args else (args[key] if isinstance(args[key], str) else _bad_input(f"{key} must be a string"))
def _opt_str_list(args: Mapping[str, Any], key: str) -> list[str] | None:
    return None if key not in args else (args[key] if (isinstance(args[key], list) and all(isinstance(it, str) for it in args[key])) else _bad_input(f"{key} must be a list of strings"))
def _opt_repos(args: Mapping[str, Any], key: str = "repos") -> str | list[str] | None:
    if key not in args:
        return None
    val = args[key]
    return val if (isinstance(val, str) or (isinstance(val, list) and all(isinstance(it, str) for it in val))) else _bad_input(f"{key} must be a repo string or list of repo strings")
def _safe_md_token(raw: Any, *, max_chars: int = 120) -> str:
    from . import mcp_observe_workspace
    return mcp_observe_workspace.sanitize_untrusted_text(raw, max_chars=max_chars).replace("`", "'").replace("[", "(").replace("]", ")")
def _ws_error_envelope(ws: Mapping[str, Any], *, title: str, schema_version: str = "1.0", extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    missing_repo = bool(ws.get("ok")) and not ws.get("repo")
    status = "missing_workspace" if missing_repo else str(ws.get("status") or "missing_workspace")
    error = "repo_slug_unknown" if missing_repo else str(ws.get("error") or status)
    remediation = "Pass repo explicitly or configure an origin remote on the workspace." if missing_repo else str(ws.get("remediation") or "Pass workspace_root or repo, configure MCP roots, or start inside a git repository.")
    return {"schema_version": schema_version, "capability_class": "observe", "read_only": True, **(dict(extra) if extra else {}), "ok": False, "status": status, "error": error, "source": ws.get("source"), "repo": ws.get("repo"), "remediation": remediation, "markdown": f"### {title} — `{status}`\n- Error: `{error}`\n- Remediation: {remediation}\n- Dashboard: https://codemower.com/app"}
def _ws_bounds(server: Any) -> tuple[list[Path | str] | None, Path | str | None]:
    ws_dir = getattr(server, "workspace_dir", None)
    if ws_dir is None:
        return None, None
    abs_ws = Path(os.path.abspath(str(Path(ws_dir).expanduser())))
    return [abs_ws], abs_ws
def _resolve_server_ws(server: Any, *, repo: str | None = None, workspace_root: str | None = None) -> tuple[dict[str, Any], Any, list[Path | str] | None]:
    from . import mcp_observe_workspace
    allowed_roots, cwd = _ws_bounds(server)
    registry = mcp_observe_workspace.load_fleet_clone_registry(fleet_config=server.fleet_config)
    ws = mcp_observe_workspace.resolve_workspace(repo=repo, workspace_root=workspace_root, mcp_roots=server.mcp_roots, allowed_roots=allowed_roots, cwd=cwd, fleet_registry=registry)
    return ws, registry, allowed_roots


def _load_default_branch_policy_dict(repo_root: Path, *, allowed_roots: Sequence[Path | str] | None = None, policy_sha: str | None = None) -> Mapping[str, Any] | None:
    """Read policy YAML strictly from the default branch commit blob (never unmerged checkout)."""
    from . import config as cm_config, mcp_observe_provenance, mcp_observe_workspace, policy_spec
    git_top, git_dir, common_dir, ws_err = mcp_observe_provenance._validate_git_workspace(repo_root, allowed_roots=allowed_roots, enforce_metadata_safety=True)
    if ws_err is not None or git_top is None or git_dir is None:
        _bad_input(f"workspace is invalid: {ws_err or 'invalid_workspace'}")
    if policy_sha is not None:
        base_sha = policy_sha.strip().lower()
        if not mcp_observe_provenance._SHA40_RE.fullmatch(base_sha):
            _bad_input("invalid default-branch policy commit SHA")
    else:
        _, base_sha = mcp_observe_provenance._resolve_base_commit(git_top, None, allowed_roots=allowed_roots, _git_dir=git_dir, _common_dir=common_dir)
    if not base_sha:
        return None
    git_prefix = (f"--git-dir={git_dir}", "--no-replace-objects")
    found: list[tuple[str, str]] = []
    for rel in (cm_config.POLICY_SPEC_REL_PATH, cm_config.LEGACY_CONFIG_REL_PATH):
        ls = mcp_observe_workspace.run_readonly_git(git_top, [*git_prefix, "ls-tree", "-z", base_sha, "--", rel])
        if ls is None or ls.returncode != 0:
            _bad_input("default-branch policy is unreadable")
        if not (entry := (ls.stdout or "").split("\x00", 1)[0].strip()):
            continue
        meta = entry.split("\t", 1)[0].split()
        if len(meta) < 3 or meta[0] not in {"100644", "100755"} or meta[1] != "blob":
            _bad_input("default-branch policy entry is not a regular blob")
        blob = mcp_observe_workspace.run_readonly_git(git_top, [*git_prefix, "cat-file", "blob", meta[2]], max_bytes=cm_config.MAX_TRUSTED_CONFIG_BYTES)
        if blob is None or blob.returncode != 0:
            _bad_input("default-branch policy blob is unreadable")
        found.append((rel, blob.stdout or ""))
    if len(found) > 1:
        _bad_input("ambiguous default-branch policy: both .code-mower/policy.yml and code-mower.yml exist")
    if not found:
        return None
    try:
        parsed = policy_spec._parse_strict_yaml(found[0][1], label=found[0][0])
    except (cm_config.ConfigError, ValueError, TypeError) as exc:
        _bad_input(f"invalid default-branch policy: {exc}")
    return parsed if isinstance(parsed, Mapping) else _bad_input("default-branch policy must be a YAML mapping")


def _run_fleet_pr_tool(server: Any, args: dict[str, Any], tool_fn: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    from . import doctor_fleet, fleet_exec, mcp_server
    repos, cfg_err = _opt_repos(args), None
    if repos is None and server.fleet_config is not None:
        cfg, err = doctor_fleet._load_fleet_config(fleet_config=server.fleet_config, env=os.environ, home=None)
        if err is not None:
            repos, cfg_err = [], mcp_server._sanitize_text(err.message, max_chars=120) or "fleet_config_error"
        else:
            try:
                repos = doctor_fleet._parse_repo_list(cfg.get("repos"))
            except (ValueError, fleet_exec.RunnerError) as exc:
                repos, cfg_err = [], mcp_server._sanitize_text(str(exc), max_chars=120) or "invalid_fleet_repos"
    try:
        res = tool_fn(repos=repos, pr_list_fetcher=server._pr_list_fetcher, cache_root=server.cache_root)
    except (ValueError, fleet_exec.RunnerError) as exc:
        _bad_input(str(exc))
    if cfg_err:
        res["coverage"] = {**res["coverage"], "complete": False, "reason": cfg_err}
    return res


def _preflight_context_workspace(server: Any, *, repo: str | None, workspace_root: str | None) -> tuple[dict[str, Any] | None, dict[str, Any], list[Path | str] | None]:
    """Validate git containment/config/alternates in strict precedence order before resolve_workspace invokes git."""
    from . import fleet_exec, mcp_observe_provenance, mcp_observe_workspace
    allowed_roots, cfg_cwd = _ws_bounds(server)
    registry = mcp_observe_workspace.load_fleet_clone_registry(fleet_config=server.fleet_config)
    env_raw = str(os.environ.get("CODE_MOWER_WORKSPACE_ROOT") or "").strip()
    clean_env = {k: v for k, v in os.environ.items() if k != "CODE_MOWER_WORKSPACE_ROOT"}
    try:
        eff_cwd: Path | str | None = cfg_cwd if cfg_cwd is not None else Path.cwd()
    except OSError:
        eff_cwd = None
    explicit_boundary: list[Path | str] | None = ([*allowed_roots, *registry.all_valid_clone_paths()] if allowed_roots is not None else None)
    client_boundary: list[Path | str] = list(explicit_boundary) if explicit_boundary is not None else list(registry.all_valid_clone_paths())
    if explicit_boundary is None:
        for cand_raw in ([env_raw] if env_raw else []) + ([eff_cwd] if eff_cwd is not None else []):
            rp, rp_err = mcp_observe_workspace.validate_directory_no_symlink(cand_raw)
            if rp_err is None and rp is not None:
                gt, gt_err = mcp_observe_workspace._find_git_root_pure(rp)
                if gt_err is None and gt is not None:
                    client_boundary.append(gt)

    norm_repo: str | None = None
    if repo is not None:
        try:
            norm_repo = fleet_exec.validate_repo(repo.strip())
        except fleet_exec.RunnerError:
            return _ws_error_envelope({"ok": False, "status": "invalid_workspace", "error": "invalid_repo_slug", "source": "tool_arg", "repo": None, "remediation": "Pass a valid GitHub owner/repo slug."}, title="Code Mower Context"), {}, explicit_boundary

    def _err(err: str, source: str | None, status: str = "invalid_workspace") -> dict[str, Any]:
        return _ws_error_envelope({"ok": False, "status": status, "error": err, "source": source, "repo": norm_repo, "remediation": "Provide an existing absolute non-symlink git repository path within allowed roots."}, title="Code Mower Context")

    hard_pfx = ("git_config_", "git_alternates_", "git_metadata_")

    def _try_validated(candidate: str | Path, source: str, *, boundary: Sequence[Path | str] | None) -> tuple[dict[str, Any] | None, str | None]:
        if pre_err := mcp_observe_provenance._validate_git_workspace(candidate, allowed_roots=boundary, enforce_metadata_safety=True)[3]:
            return None, pre_err
        ws_arg = str(candidate) if source in {"tool_arg", "mcp_roots"} else None
        call_env = clean_env if source == "cwd" else os.environ
        res = mcp_observe_workspace.resolve_workspace(repo=norm_repo, workspace_root=ws_arg, mcp_roots=(), allowed_roots=(allowed_roots if ws_arg is not None else boundary), cwd=eff_cwd, env=call_env, fleet_registry=(registry if ws_arg is not None else None))
        return ({**res, "source": source}, None) if res.get("ok") else (None, str(res.get("error") or "invalid_workspace"))

    if workspace_root is not None:
        res, err = _try_validated(workspace_root, "tool_arg", boundary=client_boundary)
        return (None, res, client_boundary) if res is not None else (_err(err or "invalid_workspace", "tool_arg"), {}, client_boundary)
    if norm_repo is not None:
        matched: list[dict[str, Any]] = []
        for clone in registry.clones_for_repo(norm_repo):
            if clone.valid and clone.resolved_path is not None:
                res, err = _try_validated(clone.resolved_path, "tool_arg", boundary=client_boundary)
                if res is not None:
                    matched.append(res)
                elif err and err.startswith(hard_pfx):
                    return _err(err, "tool_arg"), {}, client_boundary
        if len(matched) == 1:
            return None, matched[0], client_boundary
        if len(matched) > 1:
            return _err("ambiguous_repo_clones", "tool_arg", "ambiguous_workspace"), {}, client_boundary
    for item in (server.mcp_roots or ()):
        if extracted := mcp_observe_workspace._extract_mcp_root_path(item):
            res, err = _try_validated(extracted, "mcp_roots", boundary=client_boundary)
            if res is not None:
                return None, res, client_boundary
            if err and err.startswith(hard_pfx):
                return _err(err, "mcp_roots"), {}, client_boundary
    if env_raw:
        res, err = _try_validated(env_raw, "env", boundary=explicit_boundary)
        if res is not None:
            return None, res, explicit_boundary
        is_hard = bool(err and err.startswith(hard_pfx))
        return _err(err if is_hard else f"env_workspace_invalid:{err}", "env", "invalid_workspace" if is_hard else "missing_workspace"), {}, explicit_boundary
    if eff_cwd is not None:
        res, err = _try_validated(eff_cwd, "cwd", boundary=explicit_boundary)
        if res is not None:
            return None, res, explicit_boundary
        if err and err.startswith(hard_pfx):
            return _err(err, "cwd"), {}, explicit_boundary
    return _err("missing_workspace", None, "missing_workspace"), {}, explicit_boundary


def _handle_mower_context(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    from . import mcp_observe_provenance, mcp_observe_tools
    base_ref, declared = _opt_str(args, "base_ref"), _opt_str(args, "declared_builder")
    early_err, ws, prov_allowed = _preflight_context_workspace(server, repo=_opt_str(args, "repo"), workspace_root=_opt_str(args, "workspace_root"))
    if early_err is not None:
        return early_err
    if not ws.get("ok") or not ws.get("workspace_root"):
        return _ws_error_envelope(ws, title="Code Mower Context")
    ws_root = Path(ws["workspace_root"])
    prov = mcp_observe_provenance.verify_workspace_provenance(ws_root, base_ref=base_ref, declared_builder=declared, pr_labels=_opt_str_list(args, "pr_labels"), pr_assignees=_opt_str_list(args, "pr_assignees"), allowed_roots=prov_allowed)
    if prov.get("status") == "invalid_workspace":
        return _ws_error_envelope({"ok": False, "status": "invalid_workspace", "error": prov.get("error") or "invalid_workspace", "source": ws.get("source"), "repo": ws.get("repo"), "remediation": "Provide an existing absolute non-symlink git repository path within allowed roots."}, title="Code Mower Context")
    branch_name = ws["branch"]["text"] if isinstance(ws.get("branch"), Mapping) else ""
    resolved_base = prov["base_ref"]["text"] if isinstance(prov.get("base_ref"), Mapping) else "unresolved"
    default_policy_sha = prov.get("default_policy_sha") if isinstance(prov.get("default_policy_sha"), str) else None
    policy_cfg = None if default_policy_sha is None else _load_default_branch_policy_dict(ws_root, allowed_roots=prov_allowed, policy_sha=default_policy_sha)
    try:
        payload = mcp_observe_tools.build_mower_context_payload(repo=ws.get("repo"), workspace_path=None, branch=branch_name, base_ref=resolved_base, policy_config=policy_cfg, declared_builder=prov.get("declared_builder") or declared, observed_commit_builders=prov.get("all_observed_builders") or prov.get("observed_commit_builders"), configured_lanes=prov.get("configured_lanes") or None)
    except ValueError as exc:
        _bad_input(str(exc))
    if default_policy_sha is None:
        payload["policy"] = {**payload["policy"], "source": "unresolved", "resolved": False, "error": "default_branch_unresolved", "profile": "unresolved", "p2_round_limit": None, "merge_authority_lanes": []}
    fail_closed = (not prov.get("ok", False)) or bool(payload["provenance"].get("fail_closed"))
    eligible = [] if fail_closed else list(prov.get("eligible_reviewers") or [])
    lanes = list(prov.get("configured_lanes") or payload["policy"].get("merge_authority_lanes") or [])
    prov_status = str(prov.get("status") or payload["provenance"].get("status") or "unverified")
    reason = str(prov.get("error") or (prov["warnings"][0] if prov.get("warnings") else payload["provenance"].get("reason") or "ok"))
    payload["workspace_source"], payload["eligible_reviewers"] = ws.get("source"), eligible
    payload["provenance"] = {"status": prov_status, "ok": bool(prov.get("ok")) and not fail_closed, "fail_closed": fail_closed, "reason": reason, "declared_builder": prov.get("declared_builder"), "declared_builder_source": prov.get("declared_builder_source"), "observed_commit_builders": list(prov.get("observed_commit_builders") or []), "observed_pr_label_builders": list(prov.get("observed_pr_label_builders") or []), "observed_pr_assignee_builders": list(prov.get("observed_pr_assignee_builders") or []), "all_observed_builders": list(prov.get("all_observed_builders") or []), "mixed_builders": bool(prov.get("mixed_builders")), "commits_inspected": prov.get("commits_inspected", 0), "excluded_reviewers": [ln for ln in lanes if ln not in eligible], "warnings": list(prov.get("warnings") or [])}
    pol, esc, slug = payload["policy"], mcp_observe_tools._md_escape, payload.get("repo")
    pol_line = f"- Policy: `unresolved` (error: `{esc(pol.get('error') or 'default_branch_unresolved')}`)" if pol.get("resolved") is False else f"- Policy: `{pol['profile']}` (blocking: {', '.join(pol['blocking_severities'])}; p2_round_limit: {pol['p2_round_limit']}; protected paths: {len(pol['protected_paths'])})"
    payload["markdown"] = "\n".join([f"### Code Mower Context ({esc(slug or 'unknown-repo')})", f"- Branch: `{esc(payload.get('branch') or 'unknown')}` -> `{esc(payload.get('base_ref') or 'unresolved')}` (source: `{ws.get('source') or 'unknown'}`)", pol_line, f"- Provenance: `{prov_status}` (fail_closed: {str(fail_closed).lower()}; eligible reviewers: {', '.join(eligible) or 'none'})", f"- Link: {f'https://github.com/{slug}' if slug else 'https://codemower.com/app'}"])
    return payload


def _handle_mower_pr_status(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    from . import mcp_observe_tools
    pr = args["pr"]
    if type(pr) is not int or not (1 <= pr < 2**53):
        _bad_input("pr must be a positive integer")
    repo, head_sha, ws_arg = _opt_str(args, "repo"), _opt_str(args, "head_sha"), _opt_str(args, "workspace_root")
    if repo is None:
        ws, _, _ = _resolve_server_ws(server, workspace_root=ws_arg)
        if not ws.get("ok") or not ws.get("repo"):
            return _ws_error_envelope(ws, title=f"PR #{pr} Status")
        repo = ws["repo"]
    try:
        return mcp_observe_tools.mower_pr_status(repo=repo, pr=pr, head_sha=head_sha, pr_fetcher=server._pr_fetcher, cache_root=server.cache_root)
    except ValueError as exc:
        _bad_input(str(exc))


def _cov_line(cov: Mapping[str, Any]) -> str:
    fully = cov.get("fully_scanned_clones") if type(cov.get("fully_scanned_clones")) is int else cov.get("scanned_clones", 0)
    partial = cov.get("partially_scanned_clones") if type(cov.get("partially_scanned_clones")) is int else 0
    invalid_wt = cov.get("invalid_worktrees") if type(cov.get("invalid_worktrees")) is int else 0
    detail = f" (fully: {fully}, partial: {partial}, invalid worktrees: {invalid_wt})" if (partial > 0 or invalid_wt > 0) else ""
    return f"- Coverage: {cov.get('scanned_clones', 0)}/{cov.get('registered_clones', 0)} clone(s) scanned{detail}, open PRs checked: {str(bool(cov.get('open_prs_checked'))).lower()}, complete: {str(bool(cov.get('complete'))).lower()}"


def _handle_check_overlap(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    from . import mcp_observe_overlap
    allowed_roots, cwd = _ws_bounds(server)
    try:
        res = mcp_observe_overlap.check_overlap(repo=_opt_str(args, "repo"), workspace_root=_opt_str(args, "workspace_root"), mode=_opt_str(args, "mode") or "auto", paths=_opt_str_list(args, "paths"), base_ref=_opt_str(args, "base_ref"), branch=_opt_str(args, "branch"), mcp_roots=server.mcp_roots, allowed_roots=allowed_roots, fleet_config=server.fleet_config, cwd=cwd, open_prs_fetcher=server._open_prs_fetcher)
    except ValueError as exc:
        _bad_input(str(exc))
    cov, slug, status = res.get("coverage") or {}, res.get("repo"), str(res.get("status") or "incomplete_coverage")
    note = str(res.get("advisory_note") or res.get("remediation") or "Coverage is incomplete; cannot emit an unconditional all-clear.")
    empty_clear = bool(res.get("ok")) and not (res.get("target_paths") or ()) and not (res.get("overlaps") or ()) and bool(cov.get("complete"))
    target_lines = ["- Target paths: 0 (no changed paths evaluated — supply `mode='planned'` with `paths=[...]` before starting unrelated new work)"] if empty_clear else []
    hit_lines = [f"- `{_safe_md_token(o.get('source_kind'), max_chars=32)}` `{':'.join(_safe_md_token(seg, max_chars=40) for seg in str(o.get('source_id') or '').split(':'))[:64]}`: " + ", ".join(f"`{_safe_md_token(p.get('path'))}`" for p in (o.get("overlapping_paths") or ())[:5]) for o in (res.get("overlaps") or ())[:10]]
    md = "\n".join([f"### Overlap Check ({_safe_md_token(slug or 'unknown-repo')}) — `{status}`", f"- Advisory: {note}", *target_lines, _cov_line(cov), *hit_lines, f"- Link: {f'https://github.com/{slug}' if slug else 'https://codemower.com/app'}"])
    return {"schema_version": "1.0", "capability_class": "observe", "read_only": True, **res, "markdown": md}


def _handle_work_in_progress(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    from . import doctor_fleet, fleet_exec, mcp_observe_overlap
    repo, raw_repos, ws_arg = _opt_str(args, "repo"), _opt_repos(args), _opt_str(args, "workspace_root")
    repos_list: list[str] | None = None
    if raw_repos is not None:
        try:
            repos_list = doctor_fleet._parse_repo_list(raw_repos)
        except (ValueError, fleet_exec.RunnerError) as exc:
            _bad_input(str(exc))
    if ws_arg is not None:
        if repos_list is not None:
            _bad_input("pass workspace_root without repos")
        ws, _, _ = _resolve_server_ws(server, repo=repo, workspace_root=ws_arg)
        if not ws.get("ok") or not ws.get("repo"):
            return _ws_error_envelope(ws, title="Work In Progress")
        repo = ws["repo"]
    try:
        res = mcp_observe_overlap.collect_work_in_progress(repo=repo, repos=repos_list, fleet_config=server.fleet_config, open_prs_fetcher=server._open_prs_fetcher)
    except ValueError as exc:
        _bad_input(str(exc))
    cov, entries = res.get("coverage") or {}, res.get("repos") or []
    complete, status = bool(cov.get("complete")), str(res.get("status") or "incomplete_coverage")
    note = "Cross-repo WIP inventory complete (advisory)." if complete else "Coverage is incomplete; cannot emit an unconditional all-clear."
    repo_lines = [f"- `{_safe_md_token(e.get('repo'))}`: {len(e.get('worktrees') or ())} wt, {len(e.get('local_branches') or ())} local, {len(e.get('remote_branches') or ())} remote, {len(e.get('open_prs') or ())} PR(s) — https://github.com/{e.get('repo')}" for e in entries[:10]]
    md = "\n".join([f"### Work In Progress — `{status}`", f"- Advisory: {note}", _cov_line(cov), *repo_lines, *(["- Dashboard: https://codemower.com/app"] if not repo_lines else [])])
    return {"schema_version": "1.0", "capability_class": "observe", "read_only": True, **res, "markdown": md}


def _handle_fleet_health_or_insights(server: Any, args: dict[str, Any], *, insights: bool) -> dict[str, Any]:
    from . import mcp_observe_tools
    try:
        if not insights:
            return mcp_observe_tools.mower_fleet_health(fleet_config_path=server.fleet_config, health_runner=server._health_runner)
        window_days = args.get("window_days", 30)
        if type(window_days) is not int or not (1 <= window_days <= 365):
            _bad_input("window_days must be an integer between 1 and 365")
        return mcp_observe_tools.mower_insights(window_days=window_days, evaluations_source=server._evaluations_source)
    except ValueError as exc:
        _bad_input(str(exc))


def _handle_mower_agent_inbox(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    from . import mcp_observe_agent_requests
    repo = _opt_str(args, "repo")
    max_threads: int | None = None
    if "max_threads_per_repo" in args:
        raw_max = args["max_threads_per_repo"]
        if type(raw_max) is not int or not (1 <= raw_max <= mcp_observe_agent_requests.MAX_INBOX_THREADS_PER_REPO_LIMIT):
            _bad_input(f"max_threads_per_repo must be an integer between 1 and {mcp_observe_agent_requests.MAX_INBOX_THREADS_PER_REPO_LIMIT}")
        max_threads = raw_max
    early_err, ws_info, allowed_roots = _preflight_context_workspace(server, repo=repo, workspace_root=None)
    ws_root = Path(ws_info["workspace_root"]) if (early_err is None and ws_info.get("ok") and isinstance(ws_info.get("workspace_root"), str)) else None
    try:
        return mcp_observe_agent_requests.mower_agent_inbox(agent_id=_opt_str(args, "agent_id"), repo=repo, state=_opt_str(args, "state"), cursor=_opt_str(args, "cursor"), max_threads_per_repo=max_threads, fleet_config=server.fleet_config, workspace_root=ws_root, allowed_roots=allowed_roots, repo_threads_fetcher=server._agent_repo_threads_fetcher, policy_fetcher=server._agent_policy_fetcher)
    except ValueError as exc:
        _bad_input(str(exc))


def _handle_mower_request_status(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    from . import mcp_observe_agent_requests
    number = args["number"]
    if type(number) is not int or not (1 <= number < 2**53):
        _bad_input("number must be a positive integer")
    repo, req_id, ws_arg = _opt_str(args, "repo"), _opt_str(args, "request_id"), _opt_str(args, "workspace_root")
    early_err, ws_info, allowed_roots = _preflight_context_workspace(server, repo=repo, workspace_root=ws_arg)
    is_hard = early_err is not None and str(early_err.get("error") or "").startswith(("git_config_", "git_alternates_", "git_metadata_"))
    if early_err is not None and (is_hard or repo is None or ws_arg is not None):
        return _ws_error_envelope(early_err, title=f"Request Status #{number}", schema_version=mcp_observe_agent_requests.AGENT_COORD_SCHEMA_VERSION, extra={"grants_execution_authority": False, "grants_merge_authority": False})
    eff_repo = repo if repo is not None else ws_info["repo"]
    resolved_ws_root = Path(ws_info["workspace_root"]) if (early_err is None and ws_info.get("ok") and isinstance(ws_info.get("workspace_root"), str) and (ws_info.get("repo") or "").lower() == eff_repo.lower()) else None
    try:
        return mcp_observe_agent_requests.mower_request_status(repo=eff_repo, number=number, request_id=req_id, fleet_config=server.fleet_config, workspace_root=resolved_ws_root, allowed_roots=allowed_roots, thread_fetcher=server._agent_thread_fetcher, policy_fetcher=server._agent_policy_fetcher)
    except ValueError as exc:
        _bad_input(str(exc))


def build_observe_tool_specs(spec_factory: Callable[..., Any]) -> dict[str, Any]:
    """Build `_ToolSpec` entries for Observe-only tools (8 locked v4.2.0 + 2 additive v4.2.x)."""
    from . import mcp_observe_tools
    return {
        "mower_context": spec_factory(MOWER_CONTEXT_TOOL, frozenset(), frozenset({"repo", "workspace_root", "base_ref", "declared_builder", "pr_labels", "pr_assignees"}), _handle_mower_context, observe=True),
        "mower_needs_you": spec_factory(MOWER_NEEDS_YOU_TOOL, frozenset(), frozenset({"repos"}), lambda s, a: _run_fleet_pr_tool(s, a, mcp_observe_tools.mower_needs_you), observe=True),
        "mower_fleet_prs": spec_factory(MOWER_FLEET_PRS_TOOL, frozenset(), frozenset({"repos"}), lambda s, a: _run_fleet_pr_tool(s, a, mcp_observe_tools.mower_fleet_prs), observe=True),
        "mower_pr_status": spec_factory(MOWER_PR_STATUS_TOOL, frozenset({"pr"}), frozenset({"repo", "head_sha", "workspace_root"}), _handle_mower_pr_status, observe=True),
        "mower_check_overlap": spec_factory(MOWER_CHECK_OVERLAP_TOOL, frozenset(), frozenset({"repo", "workspace_root", "mode", "paths", "base_ref", "branch"}), _handle_check_overlap, observe=True),
        "mower_work_in_progress": spec_factory(MOWER_WORK_IN_PROGRESS_TOOL, frozenset(), frozenset({"repo", "repos", "workspace_root"}), _handle_work_in_progress, observe=True),
        "mower_fleet_health": spec_factory(MOWER_FLEET_HEALTH_TOOL, frozenset(), frozenset(), lambda s, a: _handle_fleet_health_or_insights(s, a, insights=False), observe=True),
        "mower_insights": spec_factory(MOWER_INSIGHTS_TOOL, frozenset(), frozenset({"window_days"}), lambda s, a: _handle_fleet_health_or_insights(s, a, insights=True), observe=True),
        "mower_agent_inbox": spec_factory(MOWER_AGENT_INBOX_TOOL, frozenset(), frozenset({"agent_id", "repo", "state", "cursor", "max_threads_per_repo"}), _handle_mower_agent_inbox, observe=True),
        "mower_request_status": spec_factory(MOWER_REQUEST_STATUS_TOOL, frozenset({"number"}), frozenset({"repo", "request_id", "workspace_root"}), _handle_mower_request_status, observe=True),
    }
