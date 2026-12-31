"""Read-only multi-clone overlap detection and shared Observe MCP git/PR inspection helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import os
from pathlib import Path
import subprocess
from typing import Any

from . import fleet_exec
from .mcp_observe_provenance import resolve_base_ref
from .mcp_observe_workspace import (
    DEFAULT_GIT_TIMEOUT, MAX_GIT_STDOUT_BYTES, MCP_OBSERVE_SCHEMA_VERSION,
    CloneEntry, _find_git_root_pure, _read_regular_file_bytes, detect_repo_slug_readonly,
    frame_untrusted_data, load_fleet_clone_registry, resolve_workspace,
    run_readonly_git, sanitize_untrusted_text, validate_directory_no_symlink,
)

DEFAULT_GH_TIMEOUT = 10.0
MAX_OPEN_PRS = 50
VALID_OVERLAP_MODES = frozenset({"planned", "working_tree", "branch", "auto"})
OpenPrsFetcher = Callable[[str], Sequence[Mapping[str, Any]]]


def _is_safe_ref(ref: str) -> bool:
    return bool(ref) and not ref.startswith("-") and ".." not in ref and "\x00" not in ref and not any(ch.isspace() for ch in ref)


def _normalize_rel_path(raw: Any, *, allow_dir_prefix: bool = False) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    is_dir = allow_dir_prefix and cleaned.endswith("/")
    body = cleaned.rstrip("/") if is_dir else cleaned
    if not body or body.startswith("/") or "\x00" in body or any(seg in {"", ".", ".."} for seg in body.split("/")):
        return None
    return f"{body}/" if is_dir else body


def _parse_porcelain_z(raw: bytes) -> dict[str, set[str]]:
    changes, tokens, idx = {}, raw.split(b"\x00"), 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        x_code, y_code = chr(entry[0]), chr(entry[1])
        path_str = entry[3:].decode("utf-8", errors="replace")
        orig_str = tokens[idx].decode("utf-8", errors="replace") if ((x_code in {"R", "C"} or y_code in {"R", "C"}) and idx < len(tokens)) else None
        if orig_str is not None:
            idx += 1
        tags = {"untracked"} if (x_code == "?" and y_code == "?") else (
            {t for cond, t in ((x_code not in {" ", "?"}, "staged"), (y_code not in {" ", "?"}, "unstaged"), (x_code == "D" or y_code == "D", "deleted"), (x_code in {"R", "C"} or y_code in {"R", "C"}, "renamed")) if cond} or {"modified"}
        )
        for cand in (path_str, orig_str):
            if cand and (norm := _normalize_rel_path(cand)):
                changes.setdefault(norm, set()).update(tags)
    return changes


def _parse_diff_name_status_z(raw: bytes) -> dict[str, set[str]]:
    changes, tokens, idx = {}, [tok for tok in raw.split(b"\x00") if tok], 0
    while idx < len(tokens):
        status = tokens[idx].decode("utf-8", errors="replace")
        idx += 1
        if status[:1] in {"R", "C"}:
            if idx + 1 >= len(tokens):
                break
            for raw_p in (tokens[idx], tokens[idx + 1]):
                if norm := _normalize_rel_path(raw_p.decode("utf-8", errors="replace")):
                    changes.setdefault(norm, set()).update({"committed", "renamed"})
            idx += 2
        elif idx < len(tokens):
            if norm := _normalize_rel_path(tokens[idx].decode("utf-8", errors="replace")):
                changes.setdefault(norm, set()).update({"committed", "deleted"} if status.startswith("D") else {"committed"})
            idx += 1
    return changes


def _collect_working_tree_changes(wt_path: Path, *, timeout: float, env: Mapping[str, str]) -> tuple[dict[str, set[str]], str | None]:
    proc = run_readonly_git(wt_path, ["status", "--porcelain=v1", "-z", "-uall"], timeout=timeout, env=env, text=False)
    return ({}, "git_status_failed") if (proc is None or proc.returncode != 0) else (_parse_porcelain_z(proc.stdout or b""), None)


def _collect_branch_diff_changes(repo_path: Path, base_ref: str, target_ref: str, *, timeout: float, env: Mapping[str, str]) -> tuple[dict[str, set[str]], str | None]:
    if not (_is_safe_ref(base_ref) and _is_safe_ref(target_ref)):
        return {}, "invalid_git_ref"
    proc = run_readonly_git(repo_path, ["--no-replace-objects", "diff", "--name-status", "-z", f"{base_ref}...{target_ref}", "--"], timeout=timeout, env=env, text=False)
    return ({}, "git_diff_failed") if (proc is None or proc.returncode != 0) else (_parse_diff_name_status_z(proc.stdout or b""), None)


def _worktree_belongs_to_clone(wt_path: Path, clone_path: Path) -> bool:
    if wt_path == clone_path:
        return True
    raw, err = _read_regular_file_bytes(wt_path / ".git", 4096)
    if raw is None or err is not None:
        return False
    text = raw.decode("utf-8", errors="replace").strip()
    if not text.startswith("gitdir:"):
        return False
    gd_raw = text[7:].strip()
    gd_path = Path(gd_raw) if Path(gd_raw).is_absolute() else (wt_path / gd_raw)
    resolved_gd, gd_err = validate_directory_no_symlink(gd_path)
    clone_git, cg_err = validate_directory_no_symlink(clone_path / ".git")
    return gd_err is None and cg_err is None and resolved_gd is not None and clone_git is not None and resolved_gd.is_relative_to(clone_git / "worktrees")


def _list_worktrees(clone_path: Path, *, timeout: float, env: Mapping[str, str]) -> tuple[list[dict[str, Any]], list[str]]:
    proc = run_readonly_git(clone_path, ["worktree", "list", "--porcelain"], timeout=timeout, env=env)
    if proc is None or proc.returncode != 0:
        return [], ["worktree_list_failed"]
    worktrees, warnings, cur = [], [], {}

    def _flush() -> None:
        if not cur.get("raw_path"):
            return
        resolved, err = validate_directory_no_symlink(cur["raw_path"])
        if err is not None or resolved is None:
            warnings.append(f"worktree_invalid:{err or 'inaccessible'}")
        elif not cur.get("bare") and not _worktree_belongs_to_clone(resolved, clone_path):
            warnings.append("worktree_invalid:gitdir_mismatch")
        elif not cur.get("bare") and (git_err := _find_git_root_pure(resolved, boundary=(clone_path, resolved))[1]) is not None:
            warnings.append(f"worktree_invalid:{git_err}")
        else:
            worktrees.append({**cur, "resolved_path": resolved})

    for line in (proc.stdout or "").splitlines():
        if not line.strip():
            _flush()
            cur = {}
        elif line.startswith(("worktree ", "HEAD ", "branch ")):
            k, v = line.split(" ", 1)
            cur[{"worktree": "raw_path", "HEAD": "head_sha", "branch": "branch"}[k]] = v.strip().removeprefix("refs/heads/") if k == "branch" else v.strip()
        elif line in {"bare", "detached"}:
            cur[line] = True
    _flush()
    return worktrees, warnings


def _default_open_prs_fetcher(repo: str, *, timeout: float = DEFAULT_GH_TIMEOUT, env: Mapping[str, str] | None = None) -> Sequence[Mapping[str, Any]]:
    valid_repo = fleet_exec.validate_repo(repo)
    run_env = dict(os.environ if env is None else env)
    proc = subprocess.run(
        ["gh", "pr", "list", "--repo", valid_repo, "--state", "open", "--limit", str(MAX_OPEN_PRS + 1), "--json", "number,title,headRefName,baseRefName,headRefOid,isCrossRepository,changedFiles,url,author,labels,updatedAt,createdAt"],
        shell=False, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=timeout, env=run_env,
    )
    if proc.returncode != 0 or len(proc.stdout or "") > MAX_GIT_STDOUT_BYTES:
        raise RuntimeError(f"gh pr list failed (exit {proc.returncode})")
    parsed = json.loads(proc.stdout or "[]")
    if not isinstance(parsed, list):
        raise RuntimeError("gh pr list returned non-list payload")
    enriched: list[dict[str, Any]] = []
    for pr in parsed[:MAX_OPEN_PRS + 1]:
        if not isinstance(pr, Mapping):
            continue
        item = dict(pr)
        pr_num = item.get("number")
        if type(pr_num) is int and pr_num > 0:
            f_proc = subprocess.run(
                ["gh", "api", f"repos/{valid_repo}/pulls/{pr_num}/files?per_page=100"],
                shell=False, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=timeout, env=run_env,
            )
            if f_proc.returncode == 0 and len(f_proc.stdout or "") <= MAX_GIT_STDOUT_BYTES:
                f_data = json.loads(f_proc.stdout or "[]")
                if isinstance(f_data, list):
                    item["files"] = f_data
        enriched.append(item)
    return enriched


def _pr_changed_paths(pr: Mapping[str, Any]) -> tuple[list[str], bool]:
    raw_files = pr.get("files")
    if not isinstance(raw_files, list):
        return [], False
    paths: set[str] = set()
    for entry in raw_files:
        if isinstance(entry, Mapping):
            for key in ("filename", "path", "previous_filename", "previousPath"):
                if norm := _normalize_rel_path(entry.get(key)):
                    paths.add(norm)
        elif norm := _normalize_rel_path(entry):
            paths.add(norm)
    changed_total = pr.get("changedFiles")
    complete = not (type(changed_total) is int and len(raw_files) < changed_total)
    return sorted(paths), complete


def _fetch_open_prs(repo: str | None, *, include_open_prs: bool, fetcher: OpenPrsFetcher | None, timeout: float, env: Mapping[str, str]) -> tuple[list[Mapping[str, Any]], bool, list[str]]:
    if not include_open_prs or not repo:
        return [], False, ["open_prs_skipped" if not include_open_prs else "repo_slug_unknown"]
    try:
        raw = fetcher(repo) if fetcher is not None else _default_open_prs_fetcher(repo, timeout=timeout, env=env)
        items = [item for item in raw if isinstance(item, Mapping)]
        if len(items) > MAX_OPEN_PRS:
            return items[:MAX_OPEN_PRS], False, ["open_prs_truncated"]
        return items, True, []
    except Exception:  # noqa: BLE001
        return [], False, ["open_prs_unavailable"]


def _list_refs(clone_path: Path, namespace: str, *, timeout: float, env: Mapping[str, str]) -> tuple[list[tuple[str, str, str]], bool]:
    proc = run_readonly_git(clone_path, ["for-each-ref", "--format=%(refname:short)%00%(objectname)%00%(refname)", namespace], timeout=timeout, env=env)
    if proc is None or proc.returncode != 0:
        return [], False
    return [(p[0], p[1], p[2]) for line in (proc.stdout or "").splitlines() if len(p := line.split("\x00")) == 3 and p[0]], True


def _resolve_base_full_ref(repo_path: Path, base_ref: str | None, *, timeout: float, env: Mapping[str, str]) -> str | None:
    if not base_ref:
        return None
    proc = run_readonly_git(repo_path, ["rev-parse", "--symbolic-full-name", base_ref], timeout=timeout, env=env)
    return (proc.stdout or "").strip() or None if (proc is not None and proc.returncode == 0) else None


def _prepare_clone_scan(clone: CloneEntry, idx: int, expected_repo: str | None, *, base_ref: str | None, timeout: float, env: Mapping[str, str]) -> tuple[str, Path | None, list[dict[str, Any]], str | None, str | None, list[str], bool]:
    label = clone.label or f"clone-{idx + 1}"
    if not clone.valid or clone.resolved_path is None:
        return label, None, [], None, None, [f"clone_unscanned:{label}:{clone.error or 'invalid'}"], False
    _, git_err = _find_git_root_pure(clone.resolved_path, boundary=(clone.resolved_path,))
    wt_check = run_readonly_git(clone.resolved_path, ["rev-parse", "--is-inside-work-tree"], timeout=timeout, env=env) if git_err is None else None
    if git_err is not None or wt_check is None or wt_check.returncode != 0 or (wt_check.stdout or "").strip() != "true":
        return label, None, [], None, None, [f"clone_unscanned:{label}:{git_err or 'not_a_git_repository'}"], False
    detected = detect_repo_slug_readonly(clone.resolved_path, timeout=timeout, env=env)
    if expected_repo and (detected is None or detected.lower() != expected_repo.lower()):
        return label, None, [], None, None, [f"clone_unscanned:{label}:clone_repo_mismatch"], False
    worktrees, wt_warns = _list_worktrees(clone.resolved_path, timeout=timeout, env=env)
    warns = [f"{label}:{w}" for w in wt_warns]
    clone_base = resolve_base_ref(clone.resolved_path, base_ref, timeout=timeout, env=env)
    base_full = _resolve_base_full_ref(clone.resolved_path, clone_base, timeout=timeout, env=env)
    if clone_base is None:
        warns.append(f"{label}:base_ref_unresolved")
    return label, clone.resolved_path, worktrees, clone_base, base_full, warns, (not wt_warns and bool(worktrees) and clone_base is not None)


def _match_targets(target_paths: Sequence[str], changes: Mapping[str, set[str]]) -> list[dict[str, Any]]:
    matched: dict[str, set[str]] = {}
    for target in target_paths:
        if target.endswith("/"):
            for path, states in changes.items():
                if path.startswith(target):
                    matched.setdefault(path, set()).update(states)
        elif target in changes:
            matched.setdefault(target, set()).update(changes[target])
    return [{"path": p, "states": sorted(matched[p])} for p in sorted(matched)]


def check_overlap(*, repo: str | None = None, workspace_root: str | Path | None = None, mode: str = "auto", paths: Sequence[str] | None = None, base_ref: str | None = None, mcp_roots: Sequence[Any] | None = None, allowed_roots: Sequence[Path | str] | None = None, fleet_config: Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: str | Path | None = None, open_prs_fetcher: OpenPrsFetcher | None = None, include_open_prs: bool = True, git_timeout: float = DEFAULT_GIT_TIMEOUT, gh_timeout: float = DEFAULT_GH_TIMEOUT) -> dict[str, Any]:
    """Advisory read-only overlap check across registered clones, worktrees, local/remote branches, and open PRs."""
    if mode not in VALID_OVERLAP_MODES:
        raise ValueError(f"unsupported overlap mode {mode!r}; expected one of {', '.join(sorted(VALID_OVERLAP_MODES))}")
    eff_env = os.environ if env is None else env
    registry = load_fleet_clone_registry(fleet_config=fleet_config, env=eff_env, home=home)
    ws = resolve_workspace(repo=repo, workspace_root=workspace_root, mcp_roots=mcp_roots, allowed_roots=allowed_roots, env=eff_env, cwd=cwd, fleet_registry=registry, timeout=git_timeout)
    target_repo = ws.get("repo") or (repo.strip() if isinstance(repo, str) and repo.strip() else None)
    self_root = Path(ws["workspace_root"]).resolve() if ws.get("ok") and ws.get("workspace_root") else None
    br_proc = run_readonly_git(self_root, ["symbolic-ref", "--quiet", "--short", "HEAD"], timeout=git_timeout, env=eff_env) if self_root is not None else None
    self_branch = (br_proc.stdout or "").strip() or None if (br_proc is not None and br_proc.returncode == 0) else None
    warnings = list(registry.warnings) + ([registry.error] if registry.error else [])
    scan_had_errors = registry.error is not None or bool(registry.warnings)

    target_paths_set: set[str] = set()
    target_source = "explicit_paths" if paths is not None else mode
    if paths is not None:
        for raw_p in paths:
            if norm := _normalize_rel_path(raw_p, allow_dir_prefix=True):
                target_paths_set.add(norm)
            else:
                warnings.append("invalid_target_path")
                scan_had_errors = True
        if not target_paths_set:
            warnings.append("empty_target_paths")
            scan_had_errors = True
    elif self_root is None:
        return {"schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": False, "status": ws.get("status") or "missing_workspace", "mode": mode, "advisory": True, "repo": target_repo, "target_paths": [], "overlaps": [], "coverage": {"registered_clones": 0, "scanned_clones": 0, "open_prs_checked": False, "complete": False, "warnings": warnings or [ws.get("error") or "missing_workspace"]}, "remediation": ws.get("remediation")}
    else:
        if mode == "planned":
            warnings.append("planned_mode_without_paths")
            scan_had_errors = True
        if mode in {"working_tree", "auto"}:
            wt_changes, err = _collect_working_tree_changes(self_root, timeout=git_timeout, env=eff_env)
            if err:
                warnings.append(f"self_{err}")
                scan_had_errors = True
            target_paths_set.update(wt_changes)
        if mode in {"branch", "auto"}:
            if (self_base := resolve_base_ref(self_root, base_ref, timeout=git_timeout, env=eff_env)) is None:
                warnings.append("self_base_ref_unresolved")
                scan_had_errors = True
            else:
                br_changes, err = _collect_branch_diff_changes(self_root, self_base, "HEAD", timeout=git_timeout, env=eff_env)
                if err:
                    warnings.append(f"self_{err}")
                    scan_had_errors = True
                target_paths_set.update(br_changes)

    target_paths = sorted(target_paths_set)
    clones = registry.clones_for_repo(target_repo) if target_repo else ()
    registered_count, scanned_count = len(clones), 0
    if registered_count == 0:
        warnings.append("no_registered_clones_in_fleet_config")
        scan_had_errors = True

    overlaps, seen_worktrees = [], set()

    def _record(kind: str, source_id: str, branch: str | None, changes: Mapping[str, set[str]], extra: Mapping[str, Any] | None = None) -> None:
        if hits := _match_targets(target_paths, changes):
            overlaps.append({"source_kind": kind, "source_id": sanitize_untrusted_text(source_id, max_chars=80), "branch": frame_untrusted_data(branch, source="git_branch", max_chars=120) if branch else None, "overlapping_paths": hits, **(dict(extra) if extra else {})})

    for idx, clone in enumerate(clones):
        clone_label, clone_path, worktrees, clone_base, base_full, c_warns, clone_ok = _prepare_clone_scan(clone, idx, target_repo, base_ref=base_ref, timeout=git_timeout, env=eff_env)
        warnings.extend(c_warns)
        if clone_path is None:
            scan_had_errors = True
            continue
        checked_out_full: set[str] = set()
        for wt_idx, wt in enumerate(worktrees):
            wt_path, wt_branch = wt["resolved_path"], wt.get("branch")
            if wt_branch:
                checked_out_full.add(f"refs/heads/{wt_branch}")
            if wt_path in seen_worktrees or wt.get("bare") or (self_root is not None and wt_path == self_root):
                seen_worktrees.add(wt_path)
                continue
            seen_worktrees.add(wt_path)
            combined: dict[str, set[str]] = {}
            wt_changes, err = _collect_working_tree_changes(wt_path, timeout=git_timeout, env=eff_env)
            if err:
                warnings.append(f"{clone_label}:worktree-{wt_idx}:{err}")
                clone_ok = False
            for p, tags in wt_changes.items():
                combined.setdefault(p, set()).update(tags)
            if clone_base is not None:
                br_changes, diff_err = _collect_branch_diff_changes(wt_path, clone_base, "HEAD", timeout=git_timeout, env=eff_env)
                if diff_err:
                    warnings.append(f"{clone_label}:worktree-{wt_idx}:{diff_err}")
                    clone_ok = False
                for p, tags in br_changes.items():
                    combined.setdefault(p, set()).update(tags)
            _record("worktree", f"{clone_label}:wt-{wt_idx}", wt_branch, combined)

        for ns, kind in (("refs/heads", "local_branch"), ("refs/remotes/origin", "remote_branch")):
            refs, refs_ok = _list_refs(clone_path, ns, timeout=git_timeout, env=eff_env)
            if not refs_ok:
                warnings.append(f"{clone_label}:refs_list_failed:{ns}")
                clone_ok = False
                continue
            if clone_base is None:
                continue
            for b_idx, (short_name, _, full_ref) in enumerate(refs):
                if full_ref in {"refs/remotes/origin/HEAD", base_full} or full_ref in checked_out_full:
                    continue
                branch_label = short_name.removeprefix("origin/") if kind == "remote_branch" else short_name
                if kind == "remote_branch" and self_root is not None and self_branch and branch_label == self_branch:
                    continue
                br_changes, diff_err = _collect_branch_diff_changes(clone_path, clone_base, full_ref, timeout=git_timeout, env=eff_env)
                if diff_err:
                    warnings.append(f"{clone_label}:{kind}_diff_failed")
                    clone_ok = False
                else:
                    _record(kind, f"{clone_label}:{kind}-{b_idx}", branch_label, br_changes)

        if clone_ok:
            scanned_count += 1
        else:
            scan_had_errors = True

    open_prs, open_prs_checked, pr_warns = _fetch_open_prs(target_repo, include_open_prs=include_open_prs, fetcher=open_prs_fetcher, timeout=gh_timeout, env=eff_env)
    warnings.extend(pr_warns)
    for pr in open_prs:
        pr_branch = pr.get("headRefName") if isinstance(pr.get("headRefName"), str) else None
        is_same_repo_self = self_root is not None and self_branch and pr_branch == self_branch and pr.get("isCrossRepository") is False
        if is_same_repo_self:
            continue
        pr_paths, files_complete = _pr_changed_paths(pr)
        if not files_complete:
            open_prs_checked = False
            warnings.append("open_pr_files_incomplete")
        pr_num = pr.get("number")
        _record("open_pr", f"pr#{pr_num}", pr_branch, {p: {"open_pr"} for p in pr_paths}, extra={"pr_number": pr_num if type(pr_num) is int else None, "title": frame_untrusted_data(pr.get("title"), source="github_pr_title", max_chars=120), "url": sanitize_untrusted_text(pr.get("url"), max_chars=200, strip_local_paths=False) or None})

    complete = (not scan_had_errors) and (scanned_count == registered_count) and (registered_count > 0) and open_prs_checked
    status = "overlap_detected" if overlaps else ("clear" if complete else "incomplete_coverage")
    note = ("Overlapping paths detected (advisory)." if complete else "Overlapping paths detected; coverage is incomplete so additional collisions may exist.") if overlaps else ("No overlapping paths detected across all registered clones, worktrees, branches, and open PRs (advisory)." if complete else "Coverage is incomplete; cannot emit an unconditional all-clear.")
    return {"schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": True, "status": status, "advisory": True, "advisory_note": note, "mode": mode, "target_source": target_source, "repo": target_repo, "target_paths": target_paths, "overlaps": overlaps, "coverage": {"registered_clones": registered_count, "scanned_clones": scanned_count, "open_prs_checked": open_prs_checked, "complete": complete, "warnings": list(dict.fromkeys(warnings))}}
