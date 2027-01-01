"""Read-only Observe MCP workspace discovery, fleet clone registry, and untrusted-data framing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import errno
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import sys
import time
from types import MappingProxyType
from typing import Any
from urllib.parse import unquote, urlparse

from . import audit_publication, config as cm_config, doctor_fleet, fleet_exec, vendor_families
from .doctor_checks import repo_slug_from_remote

MCP_OBSERVE_SCHEMA_VERSION = "1.0"
DEFAULT_GIT_TIMEOUT = 5.0
MAX_GIT_STDOUT_BYTES = 2 * 1024 * 1024
MAX_GITFILE_BYTES = 4096
MAX_FLEET_CLONES_PER_REPO, MAX_FLEET_AGENTS = 32, 64
_SAFE_AGENT_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_ALLOWED_FLEET_AGENT_KEYS = frozenset({"vendor_family", "harness", "github_actor"})
_CANONICAL_VENDOR_FAMILIES = frozenset(spec.vendor_family for spec in vendor_families.VENDOR_SPECS)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_SINGLE_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.:/-])/(?:[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*)")
_MAC_ROOT_SYMLINKS = frozenset({"/var", "/tmp", "/etc"}) if sys.platform == "darwin" else frozenset()
_SAFE_GIT_FLAGS: tuple[str, ...] = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=", "-c", "protocol.file.allow=never")


@dataclass(frozen=True, slots=True)
class CloneEntry:
    repo: str
    path: str
    resolved_path: Path | None
    label: str | None = None
    github_repo_id: int | None = None
    valid: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class FleetAgentEntry:
    agent_id: str
    vendor_family: str
    harness: str
    github_actor: str | None = None


@dataclass(frozen=True, slots=True)
class FleetCloneRegistry:
    config_path: Path
    exists: bool
    repos: tuple[str, ...]
    clones_by_repo: Mapping[str, tuple[CloneEntry, ...]]
    warnings: tuple[str, ...] = ()
    error: str | None = None
    agents: Mapping[str, FleetAgentEntry] = field(default_factory=lambda: MappingProxyType({}))

    def clones_for_repo(self, repo: str) -> tuple[CloneEntry, ...]:
        return self.clones_by_repo.get(repo.strip().lower(), ())

    def agent_for_id(self, agent_id: str) -> FleetAgentEntry | None:
        return self.agents.get(agent_id.strip().lower()) if isinstance(agent_id, str) else None

    def all_valid_clone_paths(self) -> tuple[Path, ...]:
        return tuple(c.resolved_path for entries in self.clones_by_repo.values() for c in entries if c.valid and c.resolved_path is not None)


def resolve_canonical_vendor_family(raw: object) -> str | None:
    tok = vendor_families.normalize_vendor_token(raw)
    return (tok if tok in _CANONICAL_VENDOR_FAMILIES else vendor_families.resolve_vendor_family(tok)) if tok else None


def redact_workstation_paths(text: str) -> str:
    """Replace workstation absolute paths with a fixed redaction token."""
    out = audit_publication.LOCAL_PATH_RE.sub(audit_publication.REDACTED_PATH, text)
    return _SINGLE_ABS_PATH_RE.sub(audit_publication.REDACTED_PATH, out)


def _sanitize_unbounded(raw: Any, *, strip_local_paths: bool = True) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", audit_publication.ANSI_ESCAPE_RE.sub(" ", raw))
    if strip_local_paths:
        cleaned = redact_workstation_paths(cleaned)
    for pattern in audit_publication.SECRET_OR_DENYLIST_PATTERNS:
        cleaned = pattern.sub(audit_publication.REDACTED_VALUE, cleaned)
    tokens = [audit_publication.REDACTED_VALUE if audit_publication._is_high_entropy_token(t) else t for t in cleaned.split()]
    return " ".join(tokens).strip()


def sanitize_untrusted_text(raw: Any, *, max_chars: int = 200, strip_local_paths: bool = True) -> str:
    """Bound and sanitize untrusted Git/GitHub strings for Observe MCP responses."""
    return _sanitize_unbounded(raw, strip_local_paths=strip_local_paths)[:max_chars].strip()


def frame_untrusted_data(raw: Any, *, source: str, max_chars: int = 200, strip_local_paths: bool = True) -> dict[str, Any]:
    """Wrap an untrusted string with explicit framing metadata."""
    full = _sanitize_unbounded(raw, strip_local_paths=strip_local_paths)
    return {"untrusted": True, "source": sanitize_untrusted_text(source, max_chars=64) or "unknown", "text": full[:max_chars].strip(), "truncated": len(full) > max_chars}


def _read_bounded_popen(proc: subprocess.Popen[bytes], *, timeout: float, max_bytes: int) -> bytes | None:
    assert proc.stdout is not None
    fd, chunks, total, deadline = proc.stdout.fileno(), [], 0, time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            proc.kill()
            proc.wait(timeout=1.0)
            return None
        if not select.select([fd], [], [], remaining)[0]:
            continue
        chunk = os.read(fd, min(65536, max_bytes + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            proc.kill()
            proc.wait(timeout=1.0)
            return None
    try:
        proc.wait(timeout=max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=1.0)
        return None
    return b"".join(chunks)


def run_readonly_git(repo_dir: Path, args: Sequence[str], *, timeout: float = DEFAULT_GIT_TIMEOUT, env: Mapping[str, str] | None = None, text: bool = True, max_bytes: int = MAX_GIT_STDOUT_BYTES) -> subprocess.CompletedProcess[Any] | None:
    """Execute a bounded, isolated, strictly read-only git command without external helpers or lazy fetches."""
    base = os.environ if env is None else env
    git_env = {**{k: v for k, v in base.items() if not k.startswith("GIT_")}, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    argv = ["git", "-C", str(repo_dir), *_SAFE_GIT_FLAGS, *args]
    try:
        if os.name == "posix":
            proc = subprocess.Popen(argv, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=git_env)
            try:
                out = _read_bounded_popen(proc, timeout=timeout, max_bytes=max_bytes)
            finally:
                if proc.stdout is not None:
                    proc.stdout.close()
            if out is None:
                return None
            rc = proc.returncode
        else:
            cp = subprocess.run(argv, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=False, check=False, timeout=timeout, env=git_env)
            out, rc = (cp.stdout or b""), cp.returncode
            if len(out) > max_bytes:
                return None
    except (OSError, subprocess.SubprocessError):
        return None
    return subprocess.CompletedProcess(argv, rc, out.decode("utf-8", errors="replace"), "") if text else subprocess.CompletedProcess(argv, rc, out, b"")


def _check_symlink_ancestors(path: Path) -> str | None:
    cur = path
    while cur != cur.parent:
        try:
            if str(cur) not in _MAC_ROOT_SYMLINKS and cur.is_symlink():
                return "symlink_rejected"
        except OSError:
            return "inaccessible_path"
        cur = cur.parent
    return None


def validate_directory_no_symlink(raw_path: str | Path) -> tuple[Path | None, str | None]:
    """Validate an absolute existing non-symlink directory via ancestor check and O_NOFOLLOW."""
    text = str(raw_path).strip() if isinstance(raw_path, (str, Path)) else ""
    if not text or any(ch in text for ch in ("\x00", "\n", "\r")):
        return None, "invalid_path"
    candidate = Path(text)
    if not candidate.is_absolute():
        return None, "non_absolute_path"
    if ".." in candidate.parts:
        return None, "path_traversal_rejected"
    if anc_err := _check_symlink_ancestors(candidate):
        return None, anc_err
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(candidate, flags)
    except FileNotFoundError:
        return None, "missing_path"
    except OSError as exc:
        return None, ("symlink_rejected" if exc.errno == errno.ELOOP else ("not_a_directory" if exc.errno == errno.ENOTDIR else "inaccessible_path"))
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            return None, "not_a_directory"
    except OSError:
        return None, "inaccessible_path"
    finally:
        os.close(fd)
    try:
        return candidate.resolve(strict=True), None
    except OSError:
        return None, "inaccessible_path"


def _read_regular_file_bytes(path: Path, max_bytes: int) -> tuple[bytes | None, str | None]:
    if anc_err := _check_symlink_ancestors(path):
        return None, anc_err
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None, "not_found"
    except OSError as exc:
        return None, ("symlink_rejected" if exc.errno == errno.ELOOP else "unreadable")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None, "invalid_file"
        with os.fdopen(fd, "rb", closefd=False) as fh:
            raw = fh.read(max_bytes + 1)
    except OSError:
        return None, "unreadable"
    finally:
        os.close(fd)
    return (None, "too_large") if len(raw) > max_bytes else (raw, None)


def _resolve_git_pointer(base_dir: Path, raw_target: str) -> tuple[Path | None, str | None]:
    """Resolve a git pointer path relative to base_dir without traversing symlinks."""
    text = raw_target.strip()
    if not text or any(ch in text for ch in ("\x00", "\n", "\r")):
        return None, "invalid_path"
    cand = Path(text)
    if cand.is_absolute():
        return (None, "path_traversal_rejected") if ".." in cand.parts else (cand, None)
    step = base_dir
    for part in cand.parts:
        if part in {"", "."}:
            continue
        if part == "..":
            if step == step.parent:
                return None, "path_traversal_rejected"
            step = step.parent
            continue
        step = step / part
        try:
            if str(step) not in _MAC_ROOT_SYMLINKS and step.is_symlink():
                return None, "symlink_rejected"
        except OSError:
            return None, "inaccessible_path"
    return step, None


def _is_reciprocal_worktree_gitdir(worktree_root: Path, resolved_gd: Path) -> bool:
    """Verify resolved_gd is a genuine linked-worktree gitdir pointing back to worktree_root/.git."""
    if resolved_gd.parent.name != "worktrees":
        return False
    common_expected = resolved_gd.parent.parent
    if common_expected == resolved_gd.parent:
        return False
    if _read_regular_file_bytes(resolved_gd / "HEAD", MAX_GITFILE_BYTES)[0] is None:
        return False
    if _read_regular_file_bytes(common_expected / "HEAD", MAX_GITFILE_BYTES)[0] is None:
        return False
    if validate_directory_no_symlink(common_expected / "objects")[1] is not None:
        return False
    common_raw, _ = _read_regular_file_bytes(resolved_gd / "commondir", MAX_GITFILE_BYTES)
    if common_raw is None:
        return False
    common_target, common_err = _resolve_git_pointer(resolved_gd, common_raw.decode("utf-8", errors="replace"))
    if common_err is not None or common_target is None:
        return False
    resolved_common, rc_err = validate_directory_no_symlink(common_target)
    if rc_err is not None or resolved_common != common_expected:
        return False
    back_raw, _ = _read_regular_file_bytes(resolved_gd / "gitdir", MAX_GITFILE_BYTES)
    if back_raw is None:
        return False
    back_target, back_err = _resolve_git_pointer(resolved_gd, back_raw.decode("utf-8", errors="replace"))
    if back_err is not None or back_target is None or back_target.name != ".git":
        return False
    back_parent, bp_err = validate_directory_no_symlink(back_target.parent)
    return bp_err is None and back_parent == worktree_root


def _validate_gitdir_metadata(cur: Path, resolved_gd: Path, *, boundary: Sequence[Path] | None) -> str | None:
    """Validate gitdir containment, commondir integrity, and reciprocal worktree linkage."""
    gd_in_boundary = boundary is None or any(resolved_gd == r or resolved_gd.is_relative_to(r) for r in boundary)
    commondir_path = resolved_gd / "commondir"
    try:
        commondir_st = os.lstat(commondir_path)
    except FileNotFoundError:
        commondir_st = None
    except OSError:
        return "git_metadata_inaccessible_path"
    if commondir_st is not None:
        if stat.S_ISLNK(commondir_st.st_mode):
            return "git_metadata_symlink_rejected"
        if not stat.S_ISREG(commondir_st.st_mode):
            return "git_metadata_invalid"
        common_raw, common_err = _read_regular_file_bytes(commondir_path, MAX_GITFILE_BYTES)
        if common_raw is None:
            return f"git_metadata_{common_err or 'invalid'}"
        common_target, ptr_err = _resolve_git_pointer(resolved_gd, common_raw.decode("utf-8", errors="replace"))
        if ptr_err is not None or common_target is None:
            return f"git_metadata_{ptr_err or 'invalid'}"
        resolved_common, rc_err = validate_directory_no_symlink(common_target)
        if rc_err is not None or resolved_common is None:
            return f"git_metadata_{rc_err or 'invalid'}"
        if boundary is not None and gd_in_boundary and not any(resolved_common == r or resolved_common.is_relative_to(r) for r in boundary):
            return "git_metadata_outside_allowed_roots"
        if not _is_reciprocal_worktree_gitdir(cur, resolved_gd):
            return "git_metadata_outside_allowed_roots" if not gd_in_boundary else "git_metadata_invalid"
        return None
    if not gd_in_boundary:
        return "git_metadata_outside_allowed_roots"
    return None


def _find_git_root_pure(start: Path, *, boundary: Sequence[Path] | None = None) -> tuple[Path | None, str | None]:
    """Locate enclosing git root and validate `.git` metadata in pure Python before invoking git."""
    cur = start
    while True:
        git_entry = cur / ".git"
        try:
            st = os.lstat(git_entry)
        except FileNotFoundError:
            st = None
        except OSError:
            return None, "inaccessible_path"
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                return None, "symlink_rejected"
            if stat.S_ISDIR(st.st_mode):
                if meta_err := _validate_gitdir_metadata(cur, git_entry, boundary=boundary):
                    return None, meta_err
                return cur, None
            if stat.S_ISREG(st.st_mode):
                raw, err = _read_regular_file_bytes(git_entry, MAX_GITFILE_BYTES)
                if raw is None:
                    return None, f"git_metadata_{err or 'invalid'}"
                text = raw.decode("utf-8", errors="replace").strip()
                if not text.startswith("gitdir:"):
                    return None, "git_metadata_invalid"
                target, ptr_err = _resolve_git_pointer(cur, text[len("gitdir:"):])
                if ptr_err is not None or target is None:
                    return None, f"git_metadata_{ptr_err or 'invalid'}"
                resolved_gd, gd_err = validate_directory_no_symlink(target)
                if gd_err is not None or resolved_gd is None:
                    return None, f"git_metadata_{gd_err or 'invalid'}"
                if meta_err := _validate_gitdir_metadata(cur, resolved_gd, boundary=boundary):
                    return None, meta_err
                return cur, None
            return None, "git_metadata_invalid"
        if cur == cur.parent or (boundary is not None and any(cur == r for r in boundary)):
            return None, "not_a_git_repository"
        cur = cur.parent


def detect_repo_slug_readonly(repo_dir: Path, *, timeout: float = DEFAULT_GIT_TIMEOUT, env: Mapping[str, str] | None = None) -> str | None:
    """Detect and strictly validate owner/repo slug via isolated read-only git."""
    proc = run_readonly_git(repo_dir, ["config", "--get", "remote.origin.url"], timeout=timeout, env=env)
    if proc is None or proc.returncode != 0 or not (raw := repo_slug_from_remote(proc.stdout or "")):
        return None
    try:
        return fleet_exec.validate_repo(raw)
    except fleet_exec.RunnerError:
        return None


def _parse_clone_items(repo: str, raw_items: Any) -> tuple[list[CloneEntry], list[str]]:
    entries, warnings, default_repo_id = [], [], None
    if isinstance(raw_items, Mapping):
        rid = raw_items.get("github_repo_id")
        default_repo_id = rid if type(rid) is int and rid > 0 else None
        raw_items = raw_items.get("clones", raw_items.get("paths"))
    if not isinstance(raw_items, list):
        return entries, [f"invalid_clones_list:{repo}"]
    for idx, item in enumerate(raw_items[:MAX_FLEET_CLONES_PER_REPO]):
        if isinstance(item, str):
            raw_p, label, repo_id = item, None, default_repo_id
        elif isinstance(item, Mapping):
            raw_p, raw_lbl, rid = item.get("path"), item.get("label"), item.get("github_repo_id")
            label = sanitize_untrusted_text(raw_lbl, max_chars=48) if isinstance(raw_lbl, str) and raw_lbl.strip() else None
            repo_id = (rid if type(rid) is int and rid > 0 else None) or default_repo_id
        else:
            entries.append(CloneEntry(repo, f"<entry-{idx}>", None, valid=False, error="invalid_clone_entry"))
            continue
        if not isinstance(raw_p, str):
            entries.append(CloneEntry(repo, f"<entry-{idx}>", None, label=label, github_repo_id=repo_id, valid=False, error="invalid_path"))
            continue
        resolved, err = validate_directory_no_symlink(raw_p)
        if err is not None or resolved is None:
            entries.append(CloneEntry(repo, f"<entry-{idx}>", None, label=label, github_repo_id=repo_id, valid=False, error=err or "invalid_path"))
        else:
            entries.append(CloneEntry(repo, str(resolved), resolved, label=label or resolved.name, github_repo_id=repo_id, valid=True, error=None))
    if len(raw_items) > MAX_FLEET_CLONES_PER_REPO:
        warnings.append(f"clones_truncated:{repo}")
    return entries, warnings


def _no_dup_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate_json_key:{k}")
        out[k] = v
    return out


def _parse_fleet_agents(raw_agents: Any) -> tuple[dict[str, FleetAgentEntry], list[str]]:
    if not isinstance(raw_agents, Mapping):
        return {}, ["invalid_agents_section"]
    items = list(raw_agents.items())
    if len(items) > MAX_FLEET_AGENTS:
        return {}, ["agents_truncated"]
    agents, warnings, seen = {}, [], set()
    for raw_id, spec in items:
        if not isinstance(raw_id, str) or not _SAFE_AGENT_TOKEN_RE.fullmatch(raw_id.strip()):
            warnings.append("invalid_agent_id")
            continue
        aid = raw_id.strip().lower()
        if aid in seen:
            warnings.append(f"duplicate_agent_id:{aid}")
            agents.pop(aid, None)
            continue
        seen.add(aid)
        ok_map = isinstance(spec, Mapping) and set(spec).issubset(_ALLOWED_FLEET_AGENT_KEYS)
        vf = resolve_canonical_vendor_family(spec.get("vendor_family")) if ok_map else None
        rh, ra = (spec.get("harness"), spec.get("github_actor")) if ok_map else (None, None)
        harness = rh.strip().lower() if isinstance(rh, str) and _SAFE_AGENT_TOKEN_RE.fullmatch(rh.strip()) else None
        actor_ok = ra is None or (isinstance(ra, str) and bool(cm_config.SAFE_GITHUB_LOGIN_RE.fullmatch(ra.strip())))
        if not ok_map or vf is None or harness is None or not actor_ok:
            warnings.append(f"invalid_agent_entry:{aid}")
        else:
            agents[aid] = FleetAgentEntry(aid, vf, harness, ra.strip().lower() if isinstance(ra, str) else None)
    return agents, warnings


def load_fleet_clone_registry(*, fleet_config: Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> FleetCloneRegistry:
    """Read `~/.config/code-mower/fleet.json` safely (`repos` strings + per-repo `clones`)."""
    eff_env = os.environ if env is None else env
    cfg_path = doctor_fleet._default_fleet_config_path(fleet_config=fleet_config, env=eff_env, home=home)
    raw_bytes, read_err = _read_regular_file_bytes(cfg_path, doctor_fleet.MAX_CONFIG_BYTES)
    if raw_bytes is None:
        exists = read_err not in {"not_found", "symlink_rejected", "inaccessible_path"}
        err = None if (read_err == "not_found" and fleet_config is None) else f"fleet_config_{read_err}"
        return FleetCloneRegistry(cfg_path, exists, (), {}, ((err,) if err else ()), err)
    try:
        data = json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=_no_dup_json_pairs)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        err = "fleet_config_duplicate_key" if str(exc).startswith("duplicate_json_key:") else "fleet_config_invalid_json"
        return FleetCloneRegistry(cfg_path, True, (), {}, (err,), err)
    if not isinstance(data, Mapping):
        return FleetCloneRegistry(cfg_path, True, (), {}, ("fleet_config_root_not_object",), "fleet_config_root_not_object")

    repos_map, clones_map, warnings = {}, {}, []

    def _register_repo(raw_slug: Any) -> str | None:
        try:
            slug = fleet_exec.validate_repo(raw_slug.strip()) if isinstance(raw_slug, str) else ""
        except fleet_exec.RunnerError:
            slug = ""
        if not slug:
            warnings.append("invalid_repo_entry_in_fleet_config")
            return None
        repos_map.setdefault(slug.lower(), slug)
        return slug

    raw_repos = data.get("repos")
    if isinstance(raw_repos, list):
        for item in raw_repos:
            _register_repo(item)
    elif raw_repos is not None:
        warnings.append("invalid_repos_section")

    if isinstance(raw_clones := data.get("clones"), Mapping):
        for raw_repo, raw_entries in raw_clones.items():
            if slug := _register_repo(raw_repo):
                parsed, warns = _parse_clone_items(slug, raw_entries)
                clones_map.setdefault(slug.lower(), []).extend(parsed)
                warnings.extend(warns)
    elif raw_clones is not None:
        warnings.append("invalid_clones_section")

    agents_map: dict[str, FleetAgentEntry] = {}
    if "agents" in data:
        agents_map, agent_warnings = _parse_fleet_agents(data["agents"])
        warnings.extend(agent_warnings)

    deduped: dict[str, tuple[CloneEntry, ...]] = {}
    for key, entries in clones_map.items():
        seen: set[Path] = set()
        kept = [e for e in entries if not (e.valid and e.resolved_path is not None and (e.resolved_path in seen or seen.add(e.resolved_path)))]
        if len(kept) > MAX_FLEET_CLONES_PER_REPO:
            warnings.append(f"clones_truncated:{repos_map[key]}")
            kept = kept[:MAX_FLEET_CLONES_PER_REPO]
        deduped[key] = tuple(kept)
    return FleetCloneRegistry(cfg_path, True, tuple(repos_map.values()), deduped, tuple(warnings), None, MappingProxyType(agents_map))


def _ws_error(status: str, error: str, remediation: str, *, source: str | None = None, repo: str | None = None) -> dict[str, Any]:
    return {"schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": False, "status": status, "error": error, "source": source, "workspace_root": None, "repo": repo, "remediation": remediation}


def _extract_mcp_root_path(raw_root: Any) -> str | None:
    raw = raw_root.get("uri") if isinstance(raw_root, Mapping) else getattr(raw_root, "uri", raw_root)
    if not isinstance(raw, str) or not (text := raw.strip()):
        return None
    if text.startswith("file://"):
        try:
            parsed = urlparse(text)
        except ValueError:
            return None
        return unquote(parsed.path) if parsed.netloc in {"", "localhost"} else None
    return text


def _is_lexically_within(raw: str | Path, allowed: Sequence[Path]) -> bool:
    text = str(raw).strip() if isinstance(raw, (str, Path)) else ""
    if not text or any(ch in text for ch in ("\x00", "\n", "\r")):
        return False
    cand = Path(text)
    if not cand.is_absolute() or ".." in cand.parts:
        return False
    norm = Path(os.path.normpath(str(cand)))
    return any(norm == r or norm.is_relative_to(r) or (sys.platform == "darwin" and Path(f"/private{norm}").is_relative_to(r)) for r in allowed)


def resolve_workspace(*, repo: str | None = None, workspace_root: str | Path | None = None, mcp_roots: Sequence[Any] | None = None, env: Mapping[str, str] | None = None, cwd: str | Path | None = None, fleet_registry: FleetCloneRegistry | None = None, allowed_roots: Sequence[Path | str] | None = None, timeout: float = DEFAULT_GIT_TIMEOUT) -> dict[str, Any]:
    """Resolve active workspace in strict ADR Section 3 precedence (5 levels) with fail-closed containment."""
    eff_env = os.environ if env is None else env
    norm_repo: str | None = None
    if repo is not None:
        try:
            norm_repo = fleet_exec.validate_repo(repo.strip()) if isinstance(repo, str) else ""
        except fleet_exec.RunnerError:
            norm_repo = ""
        if not norm_repo:
            return _ws_error("invalid_workspace", "invalid_repo_slug", "Pass a valid GitHub owner/repo slug.", source="tool_arg")

    explicit_allowlist: list[Path] | None = None
    if allowed_roots is not None:
        explicit_allowlist = [rp for item in allowed_roots for rp, err in (validate_directory_no_symlink(item),) if err is None and rp is not None]
        if fleet_registry is not None:
            explicit_allowlist.extend(fleet_registry.all_valid_clone_paths())

    try:
        cwd_path: Path | None = Path(cwd) if cwd is not None else Path.cwd()
    except OSError:
        cwd_path = None
    env_root_raw = str(eff_env.get("CODE_MOWER_WORKSPACE_ROOT") or "").strip()

    # Build server-trusted roots (never expanded by client-supplied mcp_roots or non-git CWD).
    server_roots: list[Path] = list(explicit_allowlist) if explicit_allowlist is not None else []
    if explicit_allowlist is None:
        if fleet_registry is not None:
            server_roots.extend(fleet_registry.all_valid_clone_paths())
        for cand_raw in ([env_root_raw] if env_root_raw else []) + ([cwd_path] if cwd_path is not None else []):
            rp, err = validate_directory_no_symlink(cand_raw)
            if err is None and rp is not None:
                git_top, g_err = _find_git_root_pure(rp)
                if g_err is None and git_top is not None:
                    server_roots.append(git_top)

    def _try_dir(raw: str | Path, *, source: str, allow_boundary: Sequence[Path] | None, require_lexical: bool = False) -> tuple[dict[str, Any] | None, str | None]:
        if require_lexical and allow_boundary is not None and not _is_lexically_within(raw, allow_boundary):
            return None, "workspace_not_allowed"
        resolved, err = validate_directory_no_symlink(raw)
        if err is not None or resolved is None:
            return None, err or "invalid_path"
        if allow_boundary is not None and not any(resolved == r or resolved.is_relative_to(r) for r in allow_boundary):
            return None, "workspace_not_allowed"
        git_top, git_err = _find_git_root_pure(resolved, boundary=allow_boundary)
        if git_err is not None or git_top is None:
            return None, git_err or "not_a_git_repository"
        if allow_boundary is not None and not any(git_top == r or git_top.is_relative_to(r) for r in allow_boundary):
            return None, "workspace_not_allowed"
        wt_check = run_readonly_git(git_top, ["rev-parse", "--is-inside-work-tree"], timeout=timeout, env=eff_env)
        if wt_check is None or wt_check.returncode != 0 or (wt_check.stdout or "").strip() != "true":
            return None, "not_a_git_repository"
        detected = detect_repo_slug_readonly(git_top, timeout=timeout, env=eff_env)
        if norm_repo and (detected is None or detected.lower() != norm_repo.lower()):
            return None, ("repo_slug_unknown" if detected is None else "repo_slug_mismatch")
        br_proc = run_readonly_git(git_top, ["symbolic-ref", "--quiet", "--short", "HEAD"], timeout=timeout, env=eff_env)
        branch = (br_proc.stdout or "").strip() if (br_proc is not None and br_proc.returncode == 0) else None
        return {
            "schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": True, "status": "resolved", "source": source,
            "workspace_root": str(git_top), "repo": detected or norm_repo,
            "branch": frame_untrusted_data(branch, source="git_branch", max_chars=120) if branch else None,
        }, None

    # 1. Explicit validated tool argument (`workspace_root` / `repo`)
    if workspace_root is not None:
        res, err = _try_dir(workspace_root, source="tool_arg", allow_boundary=server_roots, require_lexical=True)
        return res if res is not None else _ws_error("invalid_workspace", err or "invalid_workspace", "Provide an existing absolute non-symlink git repository path within allowed roots.", source="tool_arg", repo=norm_repo)
    if norm_repo is not None and fleet_registry is not None:
        matches = [res for c in fleet_registry.clones_for_repo(norm_repo) if c.valid and c.resolved_path is not None and (res := _try_dir(c.resolved_path, source="tool_arg", allow_boundary=server_roots)[0]) is not None]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return _ws_error("ambiguous_workspace", "ambiguous_repo_clones", "Multiple registered clones match repo; pass workspace_root explicitly.", source="tool_arg", repo=norm_repo)

    # 2. Negotiated MCP client `roots` (strictly contained within server-trusted roots)
    for root_item in (mcp_roots or ()):
        if extracted := _extract_mcp_root_path(root_item):
            res, _ = _try_dir(extracted, source="mcp_roots", allow_boundary=server_roots, require_lexical=True)
            if res is not None:
                return res

    # 3. Validated `CODE_MOWER_WORKSPACE_ROOT` environment variable
    if env_root_raw:
        res, err = _try_dir(env_root_raw, source="env", allow_boundary=explicit_allowlist)
        return res if res is not None else _ws_error("missing_workspace", f"env_workspace_invalid:{err}", "Fix CODE_MOWER_WORKSPACE_ROOT to point to an existing non-symlink git repository or pass workspace_root explicitly.", source="env", repo=norm_repo)

    # 4. Unambiguous server CWD (only if inside a git repo)
    if cwd_path is not None and (res := _try_dir(cwd_path, source="cwd", allow_boundary=explicit_allowlist)[0]) is not None:
        return res

    # 5. Structured `missing_workspace` error with remediation hint
    return _ws_error("missing_workspace", "missing_workspace", "Pass workspace_root or repo, configure MCP roots, set CODE_MOWER_WORKSPACE_ROOT, or start the server inside a git repository.", repo=norm_repo)


def resolve_base_ref(repo_root: Path, explicit_base: str | None = None, *, timeout: float = DEFAULT_GIT_TIMEOUT, env: Mapping[str, str] | None = None) -> str | None:
    """Re-export of `mcp_observe_provenance.resolve_base_ref`."""
    from . import mcp_observe_provenance

    return mcp_observe_provenance.resolve_base_ref(repo_root, explicit_base, timeout=timeout, env=env)


def verify_workspace_provenance(workspace_root: str | Path, *, base_ref: str | None = None, declared_builder: str | None = None, pr_labels: Sequence[str] | None = None, pr_assignees: Sequence[str] | None = None, allowed_roots: Sequence[Path | str] | None = None, env: Mapping[str, str] | None = None, timeout: float = DEFAULT_GIT_TIMEOUT) -> dict[str, Any]:
    """Re-export of `mcp_observe_provenance.verify_workspace_provenance`."""
    from . import mcp_observe_provenance

    return mcp_observe_provenance.verify_workspace_provenance(workspace_root, base_ref=base_ref, declared_builder=declared_builder, pr_labels=pr_labels, pr_assignees=pr_assignees, allowed_roots=allowed_roots, env=env, timeout=timeout)
