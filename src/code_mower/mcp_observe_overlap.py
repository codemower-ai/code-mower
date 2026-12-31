"""Read-only multi-clone overlap detection and shared Observe MCP git/PR inspection helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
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
_RESERVED_AT_RE = re.compile(r"^CODE_MOWER_RESERVED_AT\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
_REFLOG_UNIX_RE = re.compile(r"@\{(\d+)\}\Z")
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


def check_overlap(*, repo: str | None = None, workspace_root: str | Path | None = None, mode: str = "auto", paths: Sequence[str] | None = None, base_ref: str | None = None, branch: str | None = None, mcp_roots: Sequence[Any] | None = None, allowed_roots: Sequence[Path | str] | None = None, fleet_config: Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: str | Path | None = None, open_prs_fetcher: OpenPrsFetcher | None = None, include_open_prs: bool = True, git_timeout: float = DEFAULT_GIT_TIMEOUT, gh_timeout: float = DEFAULT_GH_TIMEOUT) -> dict[str, Any]:
    """Advisory read-only overlap check across registered clones, worktrees, local/remote branches, and open PRs."""
    if mode not in VALID_OVERLAP_MODES:
        raise ValueError(f"unsupported overlap mode {mode!r}; expected one of {', '.join(sorted(VALID_OVERLAP_MODES))}")
    branch_ref: str | None = None
    if branch is not None:
        if not isinstance(branch, str) or not _is_safe_ref(branch.strip()):
            raise ValueError("branch must be a safe git ref")
        branch_ref = branch.strip()
    eff_env = os.environ if env is None else env
    registry = load_fleet_clone_registry(fleet_config=fleet_config, env=eff_env, home=home)
    ws = resolve_workspace(repo=repo, workspace_root=workspace_root, mcp_roots=mcp_roots, allowed_roots=allowed_roots, env=eff_env, cwd=cwd, fleet_registry=registry, timeout=git_timeout)
    target_repo = ws.get("repo") or (repo.strip() if isinstance(repo, str) and repo.strip() else None)
    self_root = Path(ws["workspace_root"]).resolve() if ws.get("ok") and ws.get("workspace_root") else None
    br_proc = run_readonly_git(self_root, ["symbolic-ref", "--quiet", "--short", "HEAD"], timeout=git_timeout, env=eff_env) if self_root is not None else None
    self_branch = (br_proc.stdout or "").strip() or None if (br_proc is not None and br_proc.returncode == 0) else None
    branch_short = branch_ref.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/").removeprefix("origin/") if branch_ref is not None else None
    eff_self_branch = branch_short or self_branch
    same_branch_as_wt = (branch_ref is None) or (self_branch is not None and branch_short == self_branch)
    skip_self_wt = same_branch_as_wt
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
        if mode == "working_tree" and not same_branch_as_wt:
            raise ValueError("branch override cannot target working_tree mode for a different checked-out branch")
        if mode in {"working_tree", "auto"} and same_branch_as_wt:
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
                br_changes, err = _collect_branch_diff_changes(self_root, self_base, branch_ref or "HEAD", timeout=git_timeout, env=eff_env)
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
            if wt_path in seen_worktrees or wt.get("bare") or (skip_self_wt and self_root is not None and wt_path == self_root):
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

        clone_contains_self = self_root is not None and (clone_path == self_root or any(w["resolved_path"] == self_root for w in worktrees))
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
                if self_root is not None and eff_self_branch and branch_label == eff_self_branch and (kind == "remote_branch" or clone_contains_self):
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
        is_same_repo_self = self_root is not None and eff_self_branch and pr_branch == eff_self_branch and pr.get("isCrossRepository") is False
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


def _behind_ahead(repo_path: Path, base_ref: str, target_ref: str, *, timeout: float, env: Mapping[str, str]) -> tuple[int | None, int | None]:
    if not (_is_safe_ref(base_ref) and _is_safe_ref(target_ref)):
        return None, None
    proc = run_readonly_git(repo_path, ["--no-replace-objects", "rev-list", "--left-right", "--count", f"{base_ref}...{target_ref}"], timeout=timeout, env=env)
    if proc is None or proc.returncode != 0:
        return None, None
    parts = (proc.stdout or "").strip().split()
    if len(parts) != 2:
        return None, None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None, None


def _base_first_parent_shas(repo_path: Path, base_ref: str, *, timeout: float, env: Mapping[str, str]) -> set[str]:
    if not _is_safe_ref(base_ref):
        return set()
    proc = run_readonly_git(repo_path, ["--no-replace-objects", "rev-list", "--first-parent", "-n200", base_ref], timeout=timeout, env=env)
    if proc is None or proc.returncode != 0:
        return set()
    return {line.strip().lower() for line in (proc.stdout or "").splitlines() if line.strip()}


def _branch_changed_file_count(repo_path: Path, base_ref: str, target_ref: str, *, timeout: float, env: Mapping[str, str]) -> tuple[int | None, str | None]:
    if not (_is_safe_ref(base_ref) and _is_safe_ref(target_ref)):
        return None, "invalid_git_ref"
    proc = run_readonly_git(repo_path, ["--no-replace-objects", "diff", "--name-only", "-z", f"{base_ref}...{target_ref}", "--"], timeout=timeout, env=env, text=False)
    if proc is None or proc.returncode != 0:
        return None, "git_diff_failed"
    return sum(1 for tok in (proc.stdout or b"").split(b"\x00") if tok), None


def _extract_reserved_at_trailer(commit_msg: str) -> str | None:
    paragraphs = [p.strip().splitlines() for p in commit_msg.replace("\r\n", "\n").strip().split("\n\n") if p.strip()]
    if len(paragraphs) < 2:
        return None
    for line in reversed(paragraphs[-1]):
        if m := _RESERVED_AT_RE.match(line.strip()):
            return m.group(1).strip()
    return None


def _observable_branch_timestamp(repo_path: Path, full_ref: str, *, ahead: int | None, now_utc: datetime, timeout: float, env: Mapping[str, str]) -> tuple[datetime | None, str | None]:
    """Read explicit reservation trailer (only when ahead > 0) or observable local ref timestamp (never mutable author date)."""
    if not _is_safe_ref(full_ref):
        return None, None
    if ahead is not None and ahead > 0:
        msg_proc = run_readonly_git(repo_path, ["--no-replace-objects", "-c", "log.showSignature=false", "log", "-n1", "--format=%B", full_ref, "--"], timeout=timeout, env=env)
        if msg_proc is not None and msg_proc.returncode == 0 and (raw_ts := _extract_reserved_at_trailer(msg_proc.stdout or "")):
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    utc = dt.astimezone(timezone.utc)
                    if utc <= now_utc + timedelta(minutes=5):
                        return utc, "explicit_trailer"
            except (ValueError, OverflowError, OSError):
                pass
    reflog_proc = run_readonly_git(repo_path, ["log", "-g", "-n1", "--format=%gd", "--date=unix", full_ref], timeout=timeout, env=env)
    if reflog_proc is not None and reflog_proc.returncode == 0 and (m := _REFLOG_UNIX_RE.search((reflog_proc.stdout or "").strip())):
        try:
            return datetime.fromtimestamp(int(m.group(1)), tz=timezone.utc), "reflog"
        except (ValueError, OverflowError, OSError):
            pass
    gd_proc = run_readonly_git(repo_path, ["rev-parse", "--path-format=absolute", "--git-dir"], timeout=timeout, env=env)
    if gd_proc is not None and gd_proc.returncode == 0 and (gd := (gd_proc.stdout or "").strip()):
        git_dir, gd_err = validate_directory_no_symlink(gd)
        if gd_err is None and git_dir is not None:
            ref_file = git_dir / full_ref
            try:
                if ref_file.resolve().is_relative_to(git_dir):
                    return datetime.fromtimestamp(os.lstat(ref_file).st_mtime, tz=timezone.utc), "ref_mtime"
            except (ValueError, OverflowError, OSError):
                pass
    return None, None


def collect_work_in_progress(*, repo: str | None = None, repos: Sequence[str] | None = None, fleet_config: Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, open_prs_fetcher: OpenPrsFetcher | None = None, include_open_prs: bool = True, stale_reservation_hours: float = 24.0, now: datetime | None = None, git_timeout: float = DEFAULT_GIT_TIMEOUT, gh_timeout: float = DEFAULT_GH_TIMEOUT) -> dict[str, Any]:
    """Cross-repo WIP inventory across registered clones, worktrees, local/remote branches, and open PRs."""
    if isinstance(stale_reservation_hours, bool) or not isinstance(stale_reservation_hours, (int, float)) or not math.isfinite(stale_reservation_hours) or stale_reservation_hours < 0:
        raise ValueError("stale_reservation_hours must be a finite non-negative number")
    if now is not None and now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if repos is not None and (isinstance(repos, (str, bytes, Mapping)) or not isinstance(repos, Sequence)):
        raise ValueError("repos must be a sequence of owner/repo strings")
    eff_env = os.environ if env is None else env
    now_utc = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc)
    registry = load_fleet_clone_registry(fleet_config=fleet_config, env=eff_env, home=home)
    warnings = list(registry.warnings) + ([registry.error] if registry.error else [])

    try:
        requested: list[str] = []
        if repo is not None:
            requested.append(fleet_exec.validate_repo(repo.strip()) if isinstance(repo, str) else fleet_exec.validate_repo(""))
        if repos is not None:
            for r in repos:
                if not isinstance(r, str) or not r.strip():
                    raise ValueError("repos entries must be non-empty owner/repo strings")
                requested.append(fleet_exec.validate_repo(r.strip()))
    except fleet_exec.RunnerError as exc:
        raise ValueError(str(exc)) from exc
    explicit_selection = repo is not None or repos is not None
    target_repos = list(dict.fromkeys(requested)) if explicit_selection else list(registry.repos)
    total_registered, total_scanned = 0, 0
    all_prs_checked = bool(target_repos) and include_open_prs
    had_errors = registry.error is not None or bool(registry.warnings) or not target_repos
    if not target_repos:
        warnings.append("no_repos_configured")

    repo_reports: list[dict[str, Any]] = []
    for slug in target_repos:
        clones = registry.clones_for_repo(slug)
        total_registered += len(clones)
        open_prs, pr_list_checked, pr_warns = _fetch_open_prs(slug, include_open_prs=include_open_prs, fetcher=open_prs_fetcher, timeout=gh_timeout, env=eff_env)
        warnings.extend(f"{slug}:{w}" for w in pr_warns)
        pr_files_complete = pr_list_checked
        pr_branches: set[str] = set()
        prs_out: list[dict[str, Any]] = []
        for pr in open_prs:
            hb = pr.get("headRefName")
            is_cross = pr.get("isCrossRepository")
            if not isinstance(hb, str) or not hb.strip():
                pr_list_checked = False
                warnings.append(f"{slug}:open_pr_missing_head_ref")
            elif is_cross is False:
                pr_branches.add(hb)
            elif is_cross is not True:
                pr_list_checked = False
                warnings.append(f"{slug}:open_pr_origin_unknown")
            raw_files = pr.get("files")
            _, files_ok = _pr_changed_paths(pr)
            if not files_ok:
                pr_files_complete = False
                warnings.append(f"{slug}:open_pr_files_incomplete")
            raw_cf = pr.get("changedFiles")
            pr_file_count = raw_cf if (type(raw_cf) is int and raw_cf >= 0) else (len(raw_files) if isinstance(raw_files, list) else None)
            prs_out.append({"number": pr.get("number") if type(pr.get("number")) is int else None, "title": frame_untrusted_data(pr.get("title"), source="github_pr_title", max_chars=120), "head_branch": frame_untrusted_data(hb, source="git_branch", max_chars=120) if isinstance(hb, str) else None, "head_sha": pr.get("headRefOid") if isinstance(pr.get("headRefOid"), str) else None, "changed_files": pr_file_count, "url": sanitize_untrusted_text(pr.get("url"), max_chars=200, strip_local_paths=False) or None})
        all_prs_checked = all_prs_checked and pr_list_checked and pr_files_complete

        worktrees_out, local_out, remote_out = [], [], []
        seen_local, seen_remote = set(), set()
        active_repo_branches: set[str] = set()
        if not clones:
            warnings.append(f"{slug}:no_registered_clones")
            had_errors = True

        for idx, clone in enumerate(clones):
            clone_label, clone_path, worktrees, clone_base, base_full, c_warns, clone_ok = _prepare_clone_scan(clone, idx, slug, base_ref=None, timeout=git_timeout, env=eff_env)
            warnings.extend(f"{slug}:{w}" for w in c_warns)
            if clone_path is None:
                had_errors = True
                continue
            default_branch_short = clone_base.removeprefix("origin/") if clone_base else None
            first_parents = _base_first_parent_shas(clone_path, clone_base, timeout=git_timeout, env=eff_env) if clone_base else set()
            dirty_branches: set[str] = set()
            unknown_dirty_branches: set[str] = set()

            for wt_idx, wt in enumerate(worktrees):
                if wt.get("bare"):
                    continue
                wt_path, wt_branch = wt["resolved_path"], wt.get("branch")
                wt_changes, err = _collect_working_tree_changes(wt_path, timeout=git_timeout, env=eff_env)
                if err:
                    warnings.append(f"{slug}:{clone_label}:wt-{wt_idx}:{err}")
                    clone_ok = False
                    if isinstance(wt_branch, str):
                        unknown_dirty_branches.add(wt_branch)
                        active_repo_branches.add(wt_branch)
                elif wt_changes and isinstance(wt_branch, str):
                    dirty_branches.add(wt_branch)
                    active_repo_branches.add(wt_branch)
                behind, ahead = _behind_ahead(wt_path, clone_base, "HEAD", timeout=git_timeout, env=eff_env) if clone_base else (None, None)
                wt_changed_count, diff_err = _branch_changed_file_count(wt_path, clone_base, "HEAD", timeout=git_timeout, env=eff_env) if clone_base else (None, "base_unresolved")
                if diff_err is not None or ahead is None:
                    warnings.append(f"{slug}:{clone_label}:wt-{wt_idx}:{diff_err or 'rev_list_failed'}")
                    clone_ok = False
                elif wt_changed_count and isinstance(wt_branch, str):
                    active_repo_branches.add(wt_branch)
                worktrees_out.append({"clone_label": clone_label, "worktree_id": f"{clone_label}:wt-{wt_idx}", "branch": frame_untrusted_data(wt_branch, source="git_branch", max_chars=120) if wt_branch else None, "head_sha": wt.get("head_sha"), "dirty_files": None if err is not None else len(wt_changes), "commits_ahead": ahead, "commits_behind": behind, "changed_files": wt_changed_count})

            for ns, is_remote in (("refs/heads", False), ("refs/remotes/origin", True)):
                refs, refs_ok = _list_refs(clone_path, ns, timeout=git_timeout, env=eff_env)
                if not refs_ok:
                    warnings.append(f"{slug}:{clone_label}:refs_failed:{ns}")
                    clone_ok = False
                    continue
                prefix = "refs/remotes/origin/" if is_remote else "refs/heads/"
                for _, head_sha, full_ref in refs:
                    if full_ref in {"refs/remotes/origin/HEAD", base_full} or not full_ref.startswith(prefix):
                        continue
                    branch_name = full_ref[len(prefix):]
                    key = (idx, branch_name)
                    seen_set = seen_remote if is_remote else seen_local
                    if key in seen_set:
                        continue
                    seen_set.add(key)
                    behind, ahead = _behind_ahead(clone_path, clone_base, full_ref, timeout=git_timeout, env=eff_env) if clone_base else (None, None)
                    changed_count, diff_err = _branch_changed_file_count(clone_path, clone_base, full_ref, timeout=git_timeout, env=eff_env) if clone_base else (None, "base_unresolved")
                    if diff_err is not None or ahead is None or behind is None:
                        warnings.append(f"{slug}:{clone_label}:branch_inspect_failed")
                        clone_ok = False
                    if not is_remote and branch_name == default_branch_short and ahead == 0 and behind == 0 and changed_count == 0:
                        continue
                    if changed_count and changed_count > 0:
                        active_repo_branches.add(branch_name)
                    has_dirty_wt = (not is_remote) and (branch_name in dirty_branches)
                    dirty_unknown = (not is_remote) and (branch_name in unknown_dirty_branches)
                    has_pr = (branch_name in pr_branches) if pr_list_checked else None
                    obs_ts, ts_source = _observable_branch_timestamp(clone_path, full_ref, ahead=ahead, now_utc=now_utc, timeout=git_timeout, env=eff_env)
                    age_hours = round(max(0.0, (now_utc - obs_ts).total_seconds() / 3600.0), 2) if obs_ts is not None else None
                    on_base_first_parent = ahead == 0 and head_sha.lower() in first_parents
                    is_zero_diff = (not has_dirty_wt) and (not dirty_unknown) and changed_count == 0 and ahead is not None and behind is not None and (ahead > 0 or on_base_first_parent or branch_name.startswith("cm-claim/"))
                    entry = {"clone_label": clone_label, "branch": frame_untrusted_data(branch_name, source="git_branch", max_chars=120), "head_sha": head_sha, "commits_ahead": ahead, "commits_behind": behind, "changed_files": changed_count, "has_uncommitted_changes": (None if dirty_unknown else has_dirty_wt), "is_zero_diff_reservation": is_zero_diff, "has_open_pr": has_pr, "observed_age_hours": age_hours, "timestamp_source": ts_source, "stale_reservation_warning": bool(is_zero_diff and has_pr is False and age_hours is not None and age_hours > stale_reservation_hours), "_branch_raw": branch_name}
                    (remote_out if is_remote else local_out).append(entry)

            if clone_ok:
                total_scanned += 1
            else:
                had_errors = True

        # Suppress remote stale warnings when any clone has active local/dirty work on the same branch.
        for r_entry in remote_out:
            raw_name = r_entry.pop("_branch_raw", "")
            if raw_name in active_repo_branches:
                r_entry["stale_reservation_warning"] = False
        for l_entry in local_out:
            l_entry.pop("_branch_raw", None)

        repo_reports.append({"repo": slug, "worktrees": worktrees_out, "local_branches": local_out, "remote_branches": remote_out, "open_prs": prs_out})

    complete = (not had_errors) and (total_scanned == total_registered) and (total_registered > 0) and all_prs_checked
    return {"schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": True, "status": "complete" if complete else "incomplete_coverage", "advisory": True, "remote_refs_local_cache_only": True, "repos": repo_reports, "coverage": {"registered_clones": total_registered, "scanned_clones": total_scanned, "open_prs_checked": all_prs_checked, "complete": complete, "warnings": list(dict.fromkeys(warnings))}}
