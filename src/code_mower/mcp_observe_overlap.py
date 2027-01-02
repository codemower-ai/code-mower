"""Read-only multi-clone overlap detection and shared Observe MCP git/PR inspection helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import contextlib
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time
from typing import Any

from . import fleet_exec, vendor_families
from .mcp_observe_workspace import (
    DEFAULT_GIT_TIMEOUT, MAX_GIT_STDOUT_BYTES, MCP_OBSERVE_SCHEMA_VERSION,
    CloneEntry, _find_git_root_pure, _read_regular_file_bytes, _resolve_git_pointer,
    detect_repo_slug_readonly, frame_untrusted_data, load_fleet_clone_registry,
    resolve_workspace, run_readonly_git, sanitize_untrusted_text,
    validate_directory_no_symlink,
)

DEFAULT_GH_TIMEOUT = 10.0
MAX_OPEN_PRS = 50
VALID_OVERLAP_MODES = frozenset({"planned", "working_tree", "branch", "auto"})
_VALID_PR_FILE_STATUSES = frozenset({"added", "removed", "modified", "renamed", "copied", "changed", "unchanged"})
_RESERVED_AT_RE = re.compile(r"^CODE_MOWER_RESERVED_AT\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
_REFLOG_UNIX_RE = re.compile(r"@\{(\d+)\}\Z")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}\Z")
_UNSAFE_REF_TOKENS: tuple[str, ...] = ("..", "\x00", "~", "^", ":", "?", "*", "[", "\\", "@{")
_CANONICAL_CLAIM_VENDORS: frozenset[str] = frozenset({
    *(provider for provider, _ in vendor_families.PREFLIGHT_PROVIDERS.values()),
    "grok-bot",
})
OpenPrsFetcher = Callable[[str], Sequence[Mapping[str, Any]]]


def _extract_vendor_task_id(branch_name: str) -> str | None:
    prefix, sep, task_id = branch_name.partition("/")
    return task_id if (sep and task_id and prefix in _CANONICAL_CLAIM_VENDORS) else None


def _is_safe_ref(ref: str) -> bool:
    return bool(ref) and not ref.startswith("-") and not any(tok in ref for tok in _UNSAFE_REF_TOKENS) and not any(ch.isspace() for ch in ref)


def _validate_sha40(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cand = raw.lower()
    return cand if _SHA40_RE.fullmatch(cand) else None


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
    gd_target, ptr_err = _resolve_git_pointer(wt_path, text[len("gitdir:"):])
    if ptr_err is not None or gd_target is None:
        return False
    resolved_gd, gd_err = validate_directory_no_symlink(gd_target)
    clone_git, cg_err = validate_directory_no_symlink(clone_path / ".git")
    return (
        gd_err is None
        and cg_err is None
        and resolved_gd is not None
        and clone_git is not None
        and resolved_gd.parent == clone_git / "worktrees"
    )


def _list_worktrees(clone_path: Path, *, timeout: float, env: Mapping[str, str]) -> tuple[list[dict[str, Any]], list[str]]:
    proc = run_readonly_git(clone_path, ["worktree", "list", "--porcelain"], timeout=timeout, env=env)
    if proc is None or proc.returncode != 0:
        return [], ["worktree_list_failed"]
    worktrees, warnings, cur, invalid_idx = [], [], {}, 0

    def _flush() -> None:
        nonlocal invalid_idx
        if not cur.get("raw_path"):
            return
        resolved, err = validate_directory_no_symlink(cur["raw_path"])
        if err is not None or resolved is None:
            invalid_idx += 1
            warnings.append(f"worktree_invalid:{err or 'inaccessible'}:invalid-{invalid_idx}")
        elif not cur.get("bare") and not _worktree_belongs_to_clone(resolved, clone_path):
            invalid_idx += 1
            warnings.append(f"worktree_invalid:gitdir_mismatch:invalid-{invalid_idx}")
        elif not cur.get("bare") and (git_err := _find_git_root_pure(resolved, boundary=(clone_path, resolved))[1]) is not None:
            invalid_idx += 1
            warnings.append(f"worktree_invalid:{git_err}:invalid-{invalid_idx}")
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


def _kill_proc_tree(proc: subprocess.Popen[bytes], *, started_session: bool) -> None:
    if started_session and os.name == "posix" and getattr(proc, "pid", None):
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()


def _run_bounded_gh_json(argv: Sequence[str], *, timeout: float, env: Mapping[str, str], max_bytes: int = MAX_GIT_STDOUT_BYTES) -> Any:
    use_session = os.name == "posix"
    popen_kw: dict[str, Any] = {"shell": False, "stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL, "env": dict(env)}
    if use_session:
        popen_kw["start_new_session"] = True
    proc = subprocess.Popen(list(argv), **popen_kw)
    chunks: list[bytes] = []
    state: dict[str, Any] = {"oversized": False, "err": None}
    deadline = time.monotonic() + max(0.0, timeout)
    stream = proc.stdout
    assert stream is not None

    def _reader() -> None:
        total = 0
        try:
            with stream:
                while chunk := stream.read(min(65536, max_bytes + 1 - total)):
                    total += len(chunk)
                    if total > max_bytes:
                        state["oversized"] = True
                        _kill_proc_tree(proc, started_session=use_session)
                        return
                    chunks.append(chunk)
        except OSError as exc:
            state["err"] = exc

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    reader.join(timeout=max(0.0, deadline - time.monotonic()))
    if reader.is_alive():
        _kill_proc_tree(proc, started_session=use_session)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)
        raise TimeoutError("gh command timed out")
    try:
        rc = proc.wait(timeout=1.0 if state["oversized"] else max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        _kill_proc_tree(proc, started_session=use_session)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)
        raise TimeoutError("gh command timed out") from None
    finally:
        if proc.poll() is None:
            _kill_proc_tree(proc, started_session=use_session)
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)
    if state["oversized"]:
        raise RuntimeError("gh output exceeded byte limit")
    if state["err"] is not None:
        raise RuntimeError("gh stdout read failed") from state["err"]
    if rc != 0:
        raise RuntimeError(f"gh command failed (exit {rc})")
    try:
        return json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise RuntimeError("gh returned invalid JSON") from exc


def _default_open_prs_fetcher(repo: str, *, timeout: float = DEFAULT_GH_TIMEOUT, env: Mapping[str, str] | None = None, max_bytes: int = MAX_GIT_STDOUT_BYTES) -> Sequence[Mapping[str, Any]]:
    valid_repo = fleet_exec.validate_repo(repo)
    run_env = dict(os.environ if env is None else env)
    parsed = _run_bounded_gh_json(
        ["gh", "pr", "list", "--repo", valid_repo, "--state", "open", "--limit", str(MAX_OPEN_PRS + 1), "--json", "number,title,headRefName,baseRefName,headRefOid,isCrossRepository,changedFiles,url,author,labels,updatedAt,createdAt"],
        timeout=timeout, env=run_env, max_bytes=max_bytes,
    )
    if not isinstance(parsed, list):
        raise RuntimeError("gh pr list returned non-list payload")
    enriched, files_timed_out = [], False
    for idx, pr in enumerate(parsed[:MAX_OPEN_PRS + 1]):
        if not isinstance(pr, Mapping):
            raise RuntimeError("gh pr list returned malformed entry")
        item = dict(pr)
        item.pop("files", None)
        pr_num = item.get("number")
        if not files_timed_out and idx < MAX_OPEN_PRS and type(pr_num) is int and pr_num > 0:
            try:
                f_data = _run_bounded_gh_json(["gh", "api", f"repos/{valid_repo}/pulls/{pr_num}/files?per_page=100"], timeout=timeout, env=run_env, max_bytes=max_bytes)
            except TimeoutError:
                files_timed_out, f_data = True, None
            except (RuntimeError, OSError):
                f_data = None
            if isinstance(f_data, list):
                item["files"] = f_data
        enriched.append(item)
    return enriched


def _pr_changed_paths(pr: Mapping[str, Any]) -> tuple[list[str], bool]:
    raw_files = pr.get("files")
    if not isinstance(raw_files, list):
        return [], False
    paths, primary_paths, complete = set(), set(), True
    for entry in raw_files:
        if not isinstance(entry, Mapping):
            complete = False
            continue
        entry_primaries, entry_prevs = set(), set()
        for key in ("filename", "path"):
            if key in entry:
                norm = _normalize_rel_path(entry[key])
                if norm is None:
                    complete = False
                else:
                    entry_primaries.add(norm)
        if len(entry_primaries) != 1 or any(p in primary_paths for p in entry_primaries):
            complete = False
        primary_paths.update(entry_primaries)
        paths.update(entry_primaries)
        for key in ("previous_filename", "previousPath"):
            if entry.get(key) is not None:
                norm = _normalize_rel_path(entry[key])
                if norm is None:
                    complete = False
                else:
                    entry_prevs.add(norm)
        if len(entry_prevs) > 1:
            complete = False
        paths.update(entry_prevs)
        status_val = entry.get("status")
        if status_val is not None:
            norm_status = status_val.strip().lower() if isinstance(status_val, str) else ""
            if norm_status not in _VALID_PR_FILE_STATUSES or (norm_status in {"renamed", "copied"} and not entry_prevs):
                complete = False
    changed_total = pr.get("changedFiles")
    if type(changed_total) is not int or changed_total < 0 or len(raw_files) != changed_total or len(primary_paths) != changed_total:
        complete = False
    return sorted(paths), complete


def _fetch_open_prs(repo: str | None, *, include_open_prs: bool, fetcher: OpenPrsFetcher | None, timeout: float, env: Mapping[str, str]) -> tuple[list[Mapping[str, Any]], bool, list[str]]:
    if not include_open_prs or not repo:
        return [], False, ["open_prs_skipped" if not include_open_prs else "repo_slug_unknown"]
    try:
        raw = fetcher(repo) if fetcher is not None else _default_open_prs_fetcher(repo, timeout=timeout, env=env)
        if isinstance(raw, (str, bytes, bytearray, Mapping)) or not isinstance(raw, Sequence):
            return [], False, ["open_prs_unavailable"]
        items = [item for item in raw if isinstance(item, Mapping)]
        warns = ["open_prs_malformed"] if len(items) != len(raw) else []
        if len(items) > MAX_OPEN_PRS:
            return items[:MAX_OPEN_PRS], False, [*warns, "open_prs_truncated"]
        return items, not warns, warns
    except Exception:  # noqa: BLE001
        return [], False, ["open_prs_unavailable"]


def _list_refs(clone_path: Path, namespace: str, *, timeout: float, env: Mapping[str, str]) -> tuple[list[tuple[str, str, str]], bool]:
    proc = run_readonly_git(clone_path, ["for-each-ref", "--format=%(refname:short)%00%(objectname)%00%(refname)", namespace], timeout=timeout, env=env)
    if proc is None or proc.returncode != 0:
        return [], False
    return [(p[0], p[1], p[2]) for line in (proc.stdout or "").splitlines() if len(p := line.split("\x00")) == 3 and p[0]], True


def _probe_commit_sha(repo_path: Path, ref: str, *, timeout: float, env: Mapping[str, str]) -> tuple[str | None, bool]:
    if not _is_safe_ref(ref):
        return None, True
    proc = run_readonly_git(repo_path, ["--no-replace-objects", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], timeout=timeout, env=env)
    if proc is None or proc.returncode not in {0, 1}:
        return None, False
    if proc.returncode != 0:
        return None, True
    sha = (proc.stdout or "").strip().lower()
    return (sha, True) if _SHA40_RE.fullmatch(sha) else (None, False)


def _is_same_or_ancestor(repo_path: Path | None, candidate_sha: str | None, self_sha: str | None, *, timeout: float, env: Mapping[str, str]) -> bool:
    if not candidate_sha or not self_sha:
        return False
    if candidate_sha == self_sha:
        return True
    if repo_path is None or not (_SHA40_RE.fullmatch(candidate_sha) and _SHA40_RE.fullmatch(self_sha)):
        return False
    proc = run_readonly_git(repo_path, ["--no-replace-objects", "merge-base", "--is-ancestor", candidate_sha, self_sha], timeout=timeout, env=env)
    return proc is not None and proc.returncode == 0


def _resolve_unambiguous_ref(repo_path: Path, raw_ref: str, *, timeout: float, env: Mapping[str, str]) -> tuple[str | None, str | None, str | None]:
    if not isinstance(raw_ref, str):
        return None, None, "invalid"
    cleaned = raw_ref.strip()
    if not _is_safe_ref(cleaned):
        return None, None, "invalid"
    if _SHA40_RE.fullmatch(cleaned.lower()):
        sha, ok = _probe_commit_sha(repo_path, cleaned.lower(), timeout=timeout, env=env)
        return (None, sha, None) if (ok and sha is not None) else (None, None, "unresolved")
    if cleaned.startswith("refs/"):
        sha, ok = _probe_commit_sha(repo_path, cleaned, timeout=timeout, env=env)
        return (cleaned, sha, None) if (ok and sha is not None) else (None, None, "unresolved")
    candidates = tuple(dict.fromkeys((f"refs/heads/{cleaned}", f"refs/remotes/{cleaned}", f"refs/tags/{cleaned}", f"refs/{cleaned}")))
    matches: list[tuple[str, str]] = []
    for cand in candidates:
        sha, ok = _probe_commit_sha(repo_path, cand, timeout=timeout, env=env)
        if not ok:
            return None, None, "lookup_failed"
        if sha is not None:
            matches.append((cand, sha))
    if not matches:
        return None, None, "unresolved"
    if len(matches) > 1:
        return None, None, "ambiguous"
    return matches[0][0], matches[0][1], None


def _resolve_base_target(repo_path: Path, explicit_base: str | None, *, timeout: float, env: Mapping[str, str]) -> tuple[str | None, str | None, str | None, str | None]:
    if explicit_base is not None:
        if not isinstance(explicit_base, str):
            return None, None, None, "base_ref_unresolved"
        cleaned = explicit_base.strip()
        full_ref, sha, err = _resolve_unambiguous_ref(repo_path, cleaned, timeout=timeout, env=env)
        if err == "ambiguous":
            return None, None, None, "base_ref_ambiguous"
        if err is not None or sha is None:
            return None, None, None, "base_ref_unresolved"
        return (cleaned.lower() if full_ref is None else cleaned), full_ref, sha, None
    candidates: list[tuple[str, str]] = []
    head_proc = run_readonly_git(repo_path, ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], timeout=timeout, env=env)
    if head_proc is None or head_proc.returncode not in {0, 1}:
        return None, None, None, "base_ref_unresolved"
    if head_proc.returncode == 0:
        full = (head_proc.stdout or "").strip()
        short = full.removeprefix("refs/remotes/")
        if full.startswith("refs/remotes/") and short and _is_safe_ref(full) and _is_safe_ref(short):
            candidates.append((short, full))
    candidates.extend([
        ("origin/main", "refs/remotes/origin/main"), ("origin/master", "refs/remotes/origin/master"),
        ("main", "refs/heads/main"), ("master", "refs/heads/master"),
    ])
    seen: set[str] = set()
    for label, full_ref in candidates:
        if full_ref in seen:
            continue
        seen.add(full_ref)
        sha, ok = _probe_commit_sha(repo_path, full_ref, timeout=timeout, env=env)
        if not ok:
            return None, None, None, "base_ref_unresolved"
        if sha is not None:
            return label, full_ref, sha, None
    return None, None, None, "base_ref_unresolved"


def _unique_clone_labels(clones: Sequence[CloneEntry]) -> list[str]:
    raw: list[str] = []
    for i, c in enumerate(clones):
        cleaned = sanitize_untrusted_text(c.label, max_chars=56) if isinstance(c.label, str) else ""
        raw.append(cleaned or f"clone-{i + 1}")
    counts: dict[str, int] = {}
    for lbl in raw:
        counts[lbl] = counts.get(lbl, 0) + 1
    used: set[str] = {lbl for lbl, n in counts.items() if n == 1}
    out: list[str] = []
    for lbl in raw:
        if counts[lbl] == 1:
            out.append(lbl)
            continue
        suffix = 1
        cand = f"{lbl}-{suffix}"
        while cand in used:
            suffix += 1
            cand = f"{lbl}-{suffix}"
        used.add(cand)
        out.append(cand)
    return out


def _prepare_clone_scan(clone: CloneEntry, idx: int, expected_repo: str | None, *, base_ref: str | None, timeout: float, env: Mapping[str, str], label_override: str | None = None) -> tuple[str, Path | None, list[dict[str, Any]], str | None, str | None, str | None, list[str], bool, int]:
    raw_label = label_override if label_override is not None else clone.label
    label = (sanitize_untrusted_text(raw_label, max_chars=64) if isinstance(raw_label, str) else "") or f"clone-{idx + 1}"
    if not clone.valid or clone.resolved_path is None:
        return label, None, [], None, None, None, [f"clone_unscanned:{label}:{clone.error or 'invalid'}"], False, 0
    _, git_err = _find_git_root_pure(clone.resolved_path, boundary=(clone.resolved_path,))
    wt_check = run_readonly_git(clone.resolved_path, ["rev-parse", "--is-inside-work-tree"], timeout=timeout, env=env) if git_err is None else None
    if git_err is not None or wt_check is None or wt_check.returncode != 0 or (wt_check.stdout or "").strip() != "true":
        return label, None, [], None, None, None, [f"clone_unscanned:{label}:{git_err or 'not_a_git_repository'}"], False, 0
    detected = detect_repo_slug_readonly(clone.resolved_path, timeout=timeout, env=env)
    if expected_repo and (detected is None or detected.lower() != expected_repo.lower()):
        return label, None, [], None, None, None, [f"clone_unscanned:{label}:clone_repo_mismatch"], False, 0
    worktrees, wt_warns = _list_worktrees(clone.resolved_path, timeout=timeout, env=env)
    invalid_wt_count = sum(1 for w in wt_warns if w.startswith("worktree_invalid:"))
    warns = [f"{label}:{w}" for w in wt_warns]
    clone_base, base_full, base_sha, base_err = _resolve_base_target(clone.resolved_path, base_ref, timeout=timeout, env=env)
    if base_err is not None or clone_base is None:
        warns.append(f"{label}:{base_err or 'base_ref_unresolved'}")
    return label, clone.resolved_path, worktrees, clone_base, base_full, base_sha, warns, (not wt_warns and bool(worktrees) and base_err is None and clone_base is not None), invalid_wt_count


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
    if paths is not None and (isinstance(paths, (str, bytes, bytearray, Mapping)) or not isinstance(paths, Sequence)):
        raise ValueError("paths must be a sequence of relative path strings")
    base_ref_clean: str | None = None
    if base_ref is not None:
        if not isinstance(base_ref, str) or not _is_safe_ref(base_ref.strip()):
            raise ValueError("base_ref must be a safe git ref")
        base_ref_clean = base_ref.strip()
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
    sym_proc = run_readonly_git(self_root, ["symbolic-ref", "--quiet", "HEAD"], timeout=git_timeout, env=eff_env) if self_root is not None else None
    sym_full = (sym_proc.stdout or "").strip() if (sym_proc is not None and sym_proc.returncode == 0) else ""
    self_branch = sym_full[len("refs/heads/"):] if sym_full.startswith("refs/heads/") else None
    self_head_sha = _probe_commit_sha(self_root, "HEAD", timeout=git_timeout, env=eff_env)[0] if self_root is not None else None
    if branch_ref is None or branch_ref == "HEAD":
        self_target_full = f"refs/heads/{self_branch}" if self_branch is not None else None
        self_target_sha = self_head_sha
        self_target_err: str | None = None
        eff_self_branch = self_branch
        same_branch_as_wt = True
    else:
        if self_root is not None:
            self_target_full, self_target_sha, self_target_err = _resolve_unambiguous_ref(self_root, branch_ref, timeout=git_timeout, env=eff_env)
        else:
            self_target_full, self_target_sha, self_target_err = None, None, None
        if self_target_full is not None and self_target_full.startswith("refs/heads/"):
            eff_self_branch = self_target_full[len("refs/heads/"):]
        elif self_target_full is not None and self_target_full.startswith("refs/remotes/origin/"):
            eff_self_branch = self_target_full[len("refs/remotes/origin/"):]
        else:
            eff_self_branch = None
        same_branch_as_wt = self_branch is not None and (
            self_target_full == f"refs/heads/{self_branch}"
            or (self_target_full == f"refs/remotes/origin/{self_branch}" and self_head_sha is not None and self_target_sha == self_head_sha)
        )
    skip_self_wt = same_branch_as_wt
    warnings = list(registry.warnings) + ([registry.error] if registry.error else [])
    scan_had_errors = registry.error is not None or bool(registry.warnings)
    if self_target_err is not None:
        warnings.append(f"self_branch_ref_{self_target_err}")
        scan_had_errors = True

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
        return {"schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": False, "status": ws.get("status") or "missing_workspace", "mode": mode, "advisory": True, "repo": target_repo, "target_paths": [], "overlaps": [], "coverage": {"registered_clones": 0, "scanned_clones": 0, "fully_scanned_clones": 0, "partially_scanned_clones": 0, "invalid_worktrees": 0, "open_prs_checked": False, "complete": False, "warnings": warnings or [ws.get("error") or "missing_workspace"]}, "remediation": ws.get("remediation")}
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
            _, _, self_base_sha, self_base_err = _resolve_base_target(self_root, base_ref_clean, timeout=git_timeout, env=eff_env)
            if self_base_err is not None or self_base_sha is None:
                warnings.append(f"self_{self_base_err or 'base_ref_unresolved'}")
                scan_had_errors = True
            elif self_target_err is None:
                br_changes, err = _collect_branch_diff_changes(self_root, self_base_sha, self_target_sha or "HEAD", timeout=git_timeout, env=eff_env)
                if err:
                    warnings.append(f"self_{err}")
                    scan_had_errors = True
                target_paths_set.update(br_changes)

    target_paths = sorted(target_paths_set)
    clones = registry.clones_for_repo(target_repo) if target_repo else ()
    registered_count, scanned_count, partially_scanned_count, invalid_worktrees_count = len(clones), 0, 0, 0
    if registered_count == 0:
        warnings.append("no_registered_clones_in_fleet_config")
        scan_had_errors = True

    overlaps, seen_worktrees = [], set()

    def _record(kind: str, source_id: str, branch: str | None, changes: Mapping[str, set[str]], extra: Mapping[str, Any] | None = None, *, sanitized_id: bool = False) -> None:
        if hits := _match_targets(target_paths, changes):
            safe_id = source_id[:80] if sanitized_id else sanitize_untrusted_text(source_id, max_chars=80)
            overlaps.append({"source_kind": kind, "source_id": safe_id, "branch": frame_untrusted_data(branch, source="git_branch", max_chars=120) if branch else None, "overlapping_paths": hits, **(dict(extra) if extra else {})})

    clone_labels = _unique_clone_labels(clones)
    for idx, clone in enumerate(clones):
        clone_label, clone_path, worktrees, clone_base, base_full, _, c_warns, clone_ok, clone_invalid_wts = _prepare_clone_scan(clone, idx, target_repo, base_ref=base_ref_clean, timeout=git_timeout, env=eff_env, label_override=clone_labels[idx])
        warnings.extend(c_warns)
        invalid_worktrees_count += clone_invalid_wts
        if clone_path is None:
            scan_had_errors = True
            continue
        clone_scanned_any = bool(worktrees)
        clone_diff_base = base_full or clone_base
        clone_contains_self = self_root is not None and (clone_path == self_root or any(w["resolved_path"] == self_root for w in worktrees))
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
            raw_wt_sha = wt.get("head_sha")
            wt_head_sha = raw_wt_sha.strip().lower() if isinstance(raw_wt_sha, str) and _SHA40_RE.fullmatch(raw_wt_sha.strip().lower()) else None
            skip_wt_branch_diff = (
                clone_contains_self
                and wt_branch is not None
                and eff_self_branch is not None
                and wt_branch == eff_self_branch
                and self_target_full in {f"refs/heads/{wt_branch}", f"refs/remotes/origin/{wt_branch}"}
                and _is_same_or_ancestor(self_root, wt_head_sha, self_target_sha, timeout=git_timeout, env=eff_env)
            )
            if clone_diff_base is not None and not skip_wt_branch_diff:
                br_changes, diff_err = _collect_branch_diff_changes(wt_path, clone_diff_base, "HEAD", timeout=git_timeout, env=eff_env)
                if diff_err:
                    warnings.append(f"{clone_label}:worktree-{wt_idx}:{diff_err}")
                    clone_ok = False
                for p, tags in br_changes.items():
                    combined.setdefault(p, set()).update(tags)
            _record("worktree", f"{clone_label}:wt-{wt_idx}", wt_branch, combined, sanitized_id=True)

        for ns, kind in (("refs/heads", "local_branch"), ("refs/remotes/origin", "remote_branch")):
            refs, refs_ok = _list_refs(clone_path, ns, timeout=git_timeout, env=eff_env)
            if not refs_ok:
                warnings.append(f"{clone_label}:refs_list_failed:{ns}")
                clone_ok = False
                continue
            clone_scanned_any = True
            if clone_diff_base is None:
                continue
            prefix = "refs/remotes/origin/" if kind == "remote_branch" else "refs/heads/"
            for b_idx, (_, ref_sha, full_ref) in enumerate(refs):
                if full_ref in {"refs/remotes/origin/HEAD", base_full} or full_ref in checked_out_full or not full_ref.startswith(prefix):
                    continue
                branch_label = full_ref[len(prefix):]
                ref_sha_norm = ref_sha.strip().lower()
                if kind == "local_branch":
                    if clone_contains_self and (
                        (self_target_full is not None and full_ref == self_target_full)
                        or (eff_self_branch is not None and branch_label == eff_self_branch and self_target_full == f"refs/remotes/origin/{branch_label}" and _is_same_or_ancestor(self_root, ref_sha_norm, self_target_sha, timeout=git_timeout, env=eff_env))
                    ):
                        continue
                else:
                    is_same_remote_self = (
                        self_root is not None
                        and (full_ref == self_target_full or (eff_self_branch is not None and branch_label == eff_self_branch))
                        and _is_same_or_ancestor(self_root, ref_sha_norm, self_target_sha, timeout=git_timeout, env=eff_env)
                    )
                    if is_same_remote_self:
                        continue
                br_changes, diff_err = _collect_branch_diff_changes(clone_path, clone_diff_base, full_ref, timeout=git_timeout, env=eff_env)
                if diff_err:
                    warnings.append(f"{clone_label}:{kind}_diff_failed")
                    clone_ok = False
                else:
                    _record(kind, f"{clone_label}:{kind}-{b_idx}", branch_label, br_changes, sanitized_id=True)

        if clone_ok:
            scanned_count += 1
        else:
            scan_had_errors = True
            if clone_scanned_any:
                partially_scanned_count += 1

    open_prs, open_prs_checked, pr_warns = _fetch_open_prs(target_repo, include_open_prs=include_open_prs, fetcher=open_prs_fetcher, timeout=gh_timeout, env=eff_env)
    warnings.extend(pr_warns)
    for pr in open_prs:
        pr_paths, files_complete = _pr_changed_paths(pr)
        if not files_complete:
            open_prs_checked = False
            warnings.append("open_pr_files_incomplete")
        pr_branch = pr.get("headRefName") if isinstance(pr.get("headRefName"), str) else None
        raw_pr_sha = pr.get("headRefOid")
        pr_head_sha = raw_pr_sha.strip().lower() if isinstance(raw_pr_sha, str) and _SHA40_RE.fullmatch(raw_pr_sha.strip().lower()) else None
        is_same_repo_self = (
            self_root is not None
            and eff_self_branch is not None
            and pr_branch == eff_self_branch
            and pr.get("isCrossRepository") is False
            and _is_same_or_ancestor(self_root, pr_head_sha, self_target_sha, timeout=git_timeout, env=eff_env)
        )
        if is_same_repo_self:
            continue
        pr_num = pr.get("number")
        _record("open_pr", f"pr#{pr_num}", pr_branch, {p: {"open_pr"} for p in pr_paths}, extra={"pr_number": pr_num if type(pr_num) is int else None, "title": frame_untrusted_data(pr.get("title"), source="github_pr_title", max_chars=120), "url": sanitize_untrusted_text(pr.get("url"), max_chars=200, strip_local_paths=False) or None})

    complete = (not scan_had_errors) and (scanned_count == registered_count) and (registered_count > 0) and open_prs_checked
    status = "overlap_detected" if overlaps else ("clear" if complete else "incomplete_coverage")
    if overlaps:
        note = "Overlapping paths detected (advisory)." if complete else "Overlapping paths detected; coverage is incomplete so additional collisions may exist."
    elif complete and not target_paths:
        note = "No changed paths to evaluate. Supply planned paths (mode='planned', paths=[...]) before starting a new assignment."
    elif complete:
        note = "No overlapping paths detected across all registered clones, worktrees, branches, and open PRs (advisory)."
    else:
        note = "Coverage is incomplete; cannot emit an unconditional all-clear."
    return {"schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": True, "status": status, "advisory": True, "advisory_note": note, "mode": mode, "target_source": target_source, "repo": target_repo, "target_paths": target_paths, "overlaps": overlaps, "coverage": {"registered_clones": registered_count, "scanned_clones": scanned_count, "fully_scanned_clones": scanned_count, "partially_scanned_clones": partially_scanned_count, "invalid_worktrees": invalid_worktrees_count, "open_prs_checked": open_prs_checked, "complete": complete, "warnings": list(dict.fromkeys(warnings))}}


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


def _is_shallow_repo(repo_path: Path, *, timeout: float, env: Mapping[str, str]) -> bool | None:
    proc = run_readonly_git(repo_path, ["rev-parse", "--is-shallow-repository"], timeout=timeout, env=env)
    if proc is None or proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip().lower()
    return True if out == "true" else (False if out == "false" else None)


def _is_on_base_first_parent(repo_path: Path, base_sha: str | None, target_sha: str | None, *, is_shallow: bool | None = None, timeout: float, env: Mapping[str, str]) -> tuple[bool | None, bool]:
    """Return `(on_first_parent, ok)` checking full first-parent history between target_sha and base_sha."""
    norm_base = _validate_sha40(base_sha)
    norm_target = _validate_sha40(target_sha)
    if norm_base is None or norm_target is None:
        return None, False
    if norm_target == norm_base:
        return True, True
    proc = run_readonly_git(repo_path, ["--no-replace-objects", "rev-list", "--first-parent", "--parents", f"{norm_target}..{norm_base}"], timeout=timeout, env=env)
    if proc is None or proc.returncode != 0:
        return None, False
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].lower() == norm_target:
            return True, True
    shallow = _is_shallow_repo(repo_path, timeout=timeout, env=env) if is_shallow is None else is_shallow
    if shallow is not False:
        return None, False
    return False, True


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


def _observable_branch_timestamp(repo_path: Path, full_ref: str, *, ahead: int | None, now_utc: datetime, timeout: float, env: Mapping[str, str], head_sha: str | None = None) -> tuple[datetime | None, str | None]:
    """Read explicit reservation trailer (only when ahead > 0) or observable local ref timestamp (never mutable author date)."""
    if not _is_safe_ref(full_ref):
        return None, None
    pinned_sha = _validate_sha40(head_sha)
    commit_target = pinned_sha or full_ref
    if ahead is not None and ahead > 0:
        msg_proc = run_readonly_git(repo_path, ["--no-replace-objects", "-c", "log.showSignature=false", "log", "-n1", "--format=%B", commit_target, "--"], timeout=timeout, env=env)
        if msg_proc is not None and msg_proc.returncode == 0 and (raw_ts := _extract_reserved_at_trailer(msg_proc.stdout or "")):
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    utc = dt.astimezone(timezone.utc)
                    if utc <= now_utc + timedelta(minutes=5):
                        return utc, "explicit_trailer"
            except (ValueError, OverflowError, OSError):
                pass
    reflog_proc = run_readonly_git(repo_path, ["--no-replace-objects", "log", "-g", "-n1", "--format=%H%x00%gd", "--date=unix", full_ref], timeout=timeout, env=env)
    if reflog_proc is not None and reflog_proc.returncode == 0:
        parts = (reflog_proc.stdout or "").strip().split("\x00", 1)
        if len(parts) == 2 and (pinned_sha is None or _validate_sha40(parts[0]) == pinned_sha) and (m := _REFLOG_UNIX_RE.search(parts[1])):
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
                    ref_bytes, ref_err = _read_regular_file_bytes(ref_file, 128)
                    if ref_bytes is not None and ref_err is None and (pinned_sha is None or _validate_sha40(ref_bytes.decode("utf-8", errors="replace").strip()) == pinned_sha):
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
    total_registered, total_scanned, total_partially_scanned, total_invalid_worktrees = 0, 0, 0, 0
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
            pr_head_sha = _validate_sha40(pr.get("headRefOid"))
            if pr_head_sha is None:
                pr_list_checked = False
                warnings.append(f"{slug}:open_pr_invalid_head_sha")
            prs_out.append({"number": pr.get("number") if type(pr.get("number")) is int else None, "title": frame_untrusted_data(pr.get("title"), source="github_pr_title", max_chars=120), "head_branch": frame_untrusted_data(hb, source="git_branch", max_chars=120) if isinstance(hb, str) else None, "head_sha": pr_head_sha, "changed_files": pr_file_count, "url": sanitize_untrusted_text(pr.get("url"), max_chars=200, strip_local_paths=False) or None})
        all_prs_checked = all_prs_checked and pr_list_checked and pr_files_complete

        worktrees_out, local_out, remote_out = [], [], []
        seen_local, seen_remote = set(), set()
        active_repo_branches: set[str] = set()
        if not clones:
            warnings.append(f"{slug}:no_registered_clones")
            had_errors = True

        clone_labels = _unique_clone_labels(clones)
        for idx, clone in enumerate(clones):
            clone_label, clone_path, worktrees, clone_base, base_full, base_sha, c_warns, clone_ok, clone_invalid_wts = _prepare_clone_scan(clone, idx, slug, base_ref=None, timeout=git_timeout, env=eff_env, label_override=clone_labels[idx])
            warnings.extend(f"{slug}:{w}" for w in c_warns)
            total_invalid_worktrees += clone_invalid_wts
            if clone_path is None:
                had_errors = True
                continue
            clone_scanned_any = bool(worktrees)
            if base_full and base_full.startswith("refs/remotes/origin/"):
                default_branch_short: str | None = base_full[len("refs/remotes/origin/"):]
            elif base_full and base_full.startswith("refs/heads/"):
                default_branch_short = base_full[len("refs/heads/"):]
            else:
                default_branch_short = clone_base.removeprefix("origin/") if clone_base else None
            pinned_base_sha = _validate_sha40(base_sha)
            clone_is_shallow: bool | None = None
            clone_shallow_checked = False
            first_parent_cache: dict[str, tuple[bool | None, bool]] = {}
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
                wt_head_sha = _validate_sha40(wt.get("head_sha"))
                if wt_head_sha is None:
                    warnings.append(f"{slug}:{clone_label}:wt-{wt_idx}:invalid_head_sha")
                    clone_ok = False
                if pinned_base_sha is not None and wt_head_sha is not None:
                    behind, ahead = _behind_ahead(wt_path, pinned_base_sha, wt_head_sha, timeout=git_timeout, env=eff_env)
                    wt_changed_count, diff_err = _branch_changed_file_count(wt_path, pinned_base_sha, wt_head_sha, timeout=git_timeout, env=eff_env)
                else:
                    behind, ahead = (None, None)
                    wt_changed_count, diff_err = (None, "base_unresolved" if pinned_base_sha is None else "invalid_head_sha")
                if diff_err is not None or ahead is None:
                    warnings.append(f"{slug}:{clone_label}:wt-{wt_idx}:{diff_err or 'rev_list_failed'}")
                    clone_ok = False
                elif wt_changed_count and isinstance(wt_branch, str):
                    active_repo_branches.add(wt_branch)
                worktrees_out.append({"clone_label": clone_label, "worktree_id": f"{clone_label}:wt-{wt_idx}", "branch": frame_untrusted_data(wt_branch, source="git_branch", max_chars=120) if wt_branch else None, "head_sha": wt_head_sha, "dirty_files": None if err is not None else len(wt_changes), "commits_ahead": ahead, "commits_behind": behind, "changed_files": wt_changed_count})

            for ns, is_remote in (("refs/heads", False), ("refs/remotes/origin", True)):
                refs, refs_ok = _list_refs(clone_path, ns, timeout=git_timeout, env=eff_env)
                if not refs_ok:
                    warnings.append(f"{slug}:{clone_label}:refs_failed:{ns}")
                    clone_ok = False
                    continue
                clone_scanned_any = True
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
                    head_sha_valid = _validate_sha40(head_sha)
                    if head_sha_valid is None:
                        warnings.append(f"{slug}:{clone_label}:invalid_ref_sha")
                        clone_ok = False
                    if pinned_base_sha is not None and head_sha_valid is not None:
                        behind, ahead = _behind_ahead(clone_path, pinned_base_sha, head_sha_valid, timeout=git_timeout, env=eff_env)
                        changed_count, diff_err = _branch_changed_file_count(clone_path, pinned_base_sha, head_sha_valid, timeout=git_timeout, env=eff_env)
                    else:
                        behind, ahead = (None, None)
                        changed_count, diff_err = (None, "base_unresolved" if pinned_base_sha is None else "invalid_ref_sha")
                    if diff_err is not None or ahead is None or behind is None:
                        warnings.append(f"{slug}:{clone_label}:branch_inspect_failed")
                        clone_ok = False
                    is_default_branch = default_branch_short is not None and branch_name == default_branch_short
                    if not is_remote and is_default_branch and ahead == 0 and behind == 0 and changed_count == 0:
                        continue
                    if changed_count and changed_count > 0:
                        active_repo_branches.add(branch_name)
                    has_dirty_wt = (not is_remote) and (branch_name in dirty_branches)
                    dirty_unknown = (not is_remote) and (branch_name in unknown_dirty_branches)
                    has_pr = (branch_name in pr_branches) if pr_list_checked else None
                    obs_ts, ts_source = _observable_branch_timestamp(clone_path, full_ref, head_sha=head_sha_valid, ahead=ahead, now_utc=now_utc, timeout=git_timeout, env=eff_env)
                    raw_age_seconds = max(0.0, (now_utc - obs_ts).total_seconds()) if obs_ts is not None else None
                    age_hours = round(raw_age_seconds / 3600.0, 2) if raw_age_seconds is not None else None
                    is_zero_diff: bool | None = False
                    if (not is_default_branch) and (not has_dirty_wt) and (not dirty_unknown) and changed_count == 0 and ahead is not None and behind is not None:
                        if not clone_shallow_checked:
                            clone_is_shallow = _is_shallow_repo(clone_path, timeout=git_timeout, env=eff_env)
                            clone_shallow_checked = True
                        if ahead > 0:
                            if clone_is_shallow is not False:
                                warnings.append(f"{slug}:{clone_label}:shallow_history_incomplete")
                                clone_ok = False
                                is_zero_diff = None
                            else:
                                is_zero_diff = True
                        elif branch_name.startswith("cm-claim/"):
                            is_zero_diff = True
                        else:
                            if head_sha_valid is None or pinned_base_sha is None:
                                on_fp, fp_ok = None, False
                            else:
                                if head_sha_valid not in first_parent_cache:
                                    first_parent_cache[head_sha_valid] = _is_on_base_first_parent(clone_path, pinned_base_sha, head_sha_valid, is_shallow=clone_is_shallow, timeout=git_timeout, env=eff_env)
                                on_fp, fp_ok = first_parent_cache[head_sha_valid]
                            if not fp_ok or on_fp is None:
                                warnings.append(f"{slug}:{clone_label}:first_parent_history_incomplete")
                                clone_ok = False
                                is_zero_diff = None
                            else:
                                is_zero_diff = on_fp
                    entry = {"clone_label": clone_label, "branch": frame_untrusted_data(branch_name, source="git_branch", max_chars=120), "head_sha": head_sha_valid, "commits_ahead": ahead, "commits_behind": behind, "changed_files": changed_count, "has_uncommitted_changes": (None if dirty_unknown else has_dirty_wt), "is_zero_diff_reservation": is_zero_diff, "has_open_pr": has_pr, "observed_age_hours": age_hours, "timestamp_source": ts_source, "stale_reservation_warning": bool(is_zero_diff is True and has_pr is False and raw_age_seconds is not None and raw_age_seconds > stale_reservation_hours * 3600.0), "_branch_raw": branch_name}
                    (remote_out if is_remote else local_out).append(entry)

            if clone_ok:
                total_scanned += 1
            else:
                had_errors = True
                if clone_scanned_any:
                    total_partially_scanned += 1

        # Suppress remote stale warnings when any clone has active local/dirty work on the same branch,
        # and suppress cm-claim/<task-id> stale warnings when a paired <vendor>/<task-id> has active work or an open PR.
        active_claimed_task_ids = {
            tid
            for branch in (*active_repo_branches, *pr_branches)
            if (tid := _extract_vendor_task_id(branch)) is not None
        }
        for r_entry in remote_out:
            raw_name = r_entry.pop("_branch_raw", "")
            if raw_name in active_repo_branches or (raw_name.startswith("cm-claim/") and raw_name[len("cm-claim/"):] in active_claimed_task_ids):
                r_entry["stale_reservation_warning"] = False
        for l_entry in local_out:
            raw_name = l_entry.pop("_branch_raw", "")
            if raw_name.startswith("cm-claim/") and raw_name[len("cm-claim/"):] in active_claimed_task_ids:
                l_entry["stale_reservation_warning"] = False

        repo_reports.append({"repo": slug, "worktrees": worktrees_out, "local_branches": local_out, "remote_branches": remote_out, "open_prs": prs_out})

    complete = (not had_errors) and (total_scanned == total_registered) and (total_registered > 0) and all_prs_checked
    return {"schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": True, "status": "complete" if complete else "incomplete_coverage", "advisory": True, "remote_refs_local_cache_only": True, "repos": repo_reports, "coverage": {"registered_clones": total_registered, "scanned_clones": total_scanned, "fully_scanned_clones": total_scanned, "partially_scanned_clones": total_partially_scanned, "invalid_worktrees": total_invalid_worktrees, "open_prs_checked": all_prs_checked, "complete": complete, "warnings": list(dict.fromkeys(warnings))}}
