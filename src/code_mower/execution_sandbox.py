"""Execution-capable read-only audit sandbox helpers and container layer generator."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile

SANDBOX_HEALTH_SCHEMA = "code_mower.executionSandboxHealth.v1"
MIN_PYTHON_VERSION = (3, 12)
SAFE_PASSTHROUGH_ENV_KEYS = ("LANG", "LC_ALL", "TZ", "TERM")
DEFAULT_SAFE_PATH_DIRS = ("/usr/local/bin", "/usr/bin", "/bin")
_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
_GROUP_OTHER_WRITE = stat.S_IWGRP | stat.S_IWOTH
_PYTHON_IMAGES = {v: f"python:{v}-slim-bookworm" for v in ("3.12", "3.13", "3.14")}
_NODE_IMAGES = {20: "node:20-bookworm-slim", 22: "node:22-bookworm-slim"}
_SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_PYVENV_VERSION_RE = re.compile(r"^(\d+)\.(\d+)(?:$|\.\d+(?:$|[.\s+-]|(?:a|b|rc)\d+(?:$|[.\s+-])))")
_PROBE_CODE = "import importlib.util, json, sys; print(json.dumps({'version': list(sys.version_info[:3]), 'pytest': importlib.util.find_spec('pytest') is not None, 'unittest': importlib.util.find_spec('unittest') is not None}))"


class ExecutionSandboxError(ValueError):
    """Raised when sandbox paths, permissions, or container parameters fail validation."""


@dataclass(frozen=True)
class ExecutionSandboxSpec:
    worktree_root: Path
    readonly_venv: Path | None = None
    tmp_root: Path | None = None
    extra_bin_dirs: tuple[Path, ...] = ()
    allow_network: bool = False


@dataclass(frozen=True)
class ExecutionSandboxPlan:
    spec: ExecutionSandboxSpec
    worktree_root: Path
    readonly_venv: Path | None
    run_root: Path
    tmp_dir: Path
    home_dir: Path
    env: dict[str, str]

    def cleanup(self) -> None:
        shutil.rmtree(self.run_root, ignore_errors=True)


@dataclass(frozen=True)
class SandboxHealthReport:
    schema: str
    healthy: bool
    venv_dir: str
    python_executable: str | None
    python_version: str | None
    python_version_ok: bool
    readonly_permissions_ok: bool
    pytest_available: bool
    unittest_available: bool
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "issues": list(self.issues)}


def _stat_result(path: Path, *, follow: bool = False) -> os.stat_result | None:
    try:
        return (os.stat if follow else os.lstat)(path)
    except (OSError, ValueError):
        return None


def _is_readonly_mount(path: Path) -> bool:
    if not hasattr(os, "statvfs") or not hasattr(os, "ST_RDONLY"):
        return False
    try:
        return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
    except (OSError, ValueError):
        return False


def _resolve_strict(path: Path) -> Path | None:
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None


def _validate_dir(raw_path: Path, label: str, *, reject_inside: Path | None = None, reject_pathsep: bool = False) -> Path:
    if not isinstance(raw_path, Path) or not str(raw_path) or "\x00" in str(raw_path) or not raw_path.is_absolute() or ".." in raw_path.parts:
        raise ExecutionSandboxError(f"{label} must be an absolute resolved Path")
    if (st := _stat_result(raw_path)) is None or stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ExecutionSandboxError(f"{label} must be a non-symlink existing directory")
    for cur in raw_path.parents:
        if cur.is_symlink() and not (cur.parent == Path("/") and _resolve_strict(cur) == Path("/private") / cur.name):
            raise ExecutionSandboxError(f"{label} traverses a symlinked ancestor")
    if (resolved := _resolve_strict(raw_path)) is None:
        raise ExecutionSandboxError(f"{label} cannot be resolved safely")
    if reject_pathsep and os.pathsep in str(resolved):
        raise ExecutionSandboxError(f"{label} must not contain path separator {os.pathsep!r}")
    if reject_inside is not None and (resolved == reject_inside or resolved.is_relative_to(reject_inside)):
        raise ExecutionSandboxError(f"{label} must not reside inside worktree_root")
    return resolved


def _locate_venv_python(venv_root: Path) -> tuple[Path, Path]:
    for subdir, exe_name in (("bin", "python"), ("Scripts", "python.exe")):
        bin_dir = venv_root / subdir
        if (st := _stat_result(bin_dir)) is None:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ExecutionSandboxError("readonly_venv bin directory must not be a symlink")
        if (resolved_bin := _resolve_strict(bin_dir)) is None or not resolved_bin.is_relative_to(venv_root):
            raise ExecutionSandboxError("readonly_venv bin directory escapes venv root")
        if (py_exe := resolved_bin / exe_name).is_file() and os.access(py_exe, os.X_OK):
            return resolved_bin, py_exe
    raise ExecutionSandboxError("readonly_venv is missing an executable bin/python")


def build_sandbox_env(
    worktree_root: Path, *, readonly_venv: Path | None = None, tmp_root: Path | None = None,
    extra_bin_dirs: Sequence[Path] = (), allow_network: bool = False, source_env: Mapping[str, str] | None = None,
) -> ExecutionSandboxPlan:
    """Validate inputs, create an isolated 0o700 temp tree, and return a minimal env."""
    worktree = _validate_dir(worktree_root, "worktree_root")
    if worktree == Path(worktree.anchor):
        raise ExecutionSandboxError("worktree_root must not be filesystem root")
    venv_root = venv_bin = None
    if readonly_venv is not None:
        venv_root = _validate_dir(readonly_venv, "readonly_venv", reject_inside=worktree, reject_pathsep=True)
        venv_bin, py_exe = _locate_venv_python(venv_root)
        if os.pathsep in str(venv_bin):
            raise ExecutionSandboxError(f"readonly_venv bin must not contain path separator {os.pathsep!r}")
        if (resolved_py := _resolve_strict(py_exe)) is None or resolved_py.is_relative_to(worktree):
            raise ExecutionSandboxError("readonly_venv python must not reside inside worktree_root")
    extra_bins = [_validate_dir(p, f"extra_bin_dirs[{i}]", reject_inside=worktree, reject_pathsep=True) for i, p in enumerate(extra_bin_dirs)]
    resolved_tmp = _validate_dir(tmp_root, "tmp_root", reject_inside=worktree) if tmp_root is not None else Path(tempfile.gettempdir()).resolve(strict=True)
    if resolved_tmp == worktree or resolved_tmp.is_relative_to(worktree):
        raise ExecutionSandboxError("tmp_root must not reside inside worktree_root")
    run_root = Path(tempfile.mkdtemp(prefix="code-mower-sandbox-", dir=str(resolved_tmp))).resolve(strict=True)
    try:
        if run_root.is_relative_to(worktree):
            raise ExecutionSandboxError("isolated temp directory must not reside inside worktree_root")
        os.chmod(run_root, 0o700)
        dirs = {n: run_root / n for n in ("tmp", "home", "pytest", "ruff-cache", "mypy-cache")}
        for subdir in dirs.values():
            subdir.mkdir(mode=0o700, exist_ok=False)
            os.chmod(subdir, 0o700)
    except Exception:
        shutil.rmtree(run_root, ignore_errors=True)
        raise
    ambient = os.environ if source_env is None else source_env
    env = {
        "LANG": "C.UTF-8",
        **{k: v for k in SAFE_PASSTHROUGH_ENV_KEYS if isinstance((v := ambient.get(k)), str) and v and "\x00" not in v},
        "PATH": os.pathsep.join(dict.fromkeys(([str(venv_bin)] if venv_bin else []) + [str(p) for p in extra_bins] + list(DEFAULT_SAFE_PATH_DIRS))),
        "HOME": str(dirs["home"]), "TMPDIR": str(dirs["tmp"]), "TEMP": str(dirs["tmp"]), "TMP": str(dirs["tmp"]),
        "PYTEST_DEBUG_TEMPROOT": str(dirs["pytest"]), "PYTEST_ADDOPTS": "-p no:cacheprovider",
        "RUFF_CACHE_DIR": str(dirs["ruff-cache"]), "MYPY_CACHE_DIR": str(dirs["mypy-cache"]),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        **({"VIRTUAL_ENV": str(venv_root)} if venv_root is not None else {}),
        **({"PIP_NO_INDEX": "1", "UV_OFFLINE": "1", "npm_config_offline": "true"} if not allow_network else {}),
    }
    return ExecutionSandboxPlan(ExecutionSandboxSpec(worktree, venv_root, resolved_tmp, tuple(extra_bins), allow_network), worktree, venv_root, run_root, dirs["tmp"], dirs["home"], env)


def _has_effective_write_access(path: Path) -> bool:
    try:
        if os.access in os.supports_effective_ids:
            return os.access(path, os.W_OK, effective_ids=True)
        return os.access(path, os.W_OK)
    except (OSError, ValueError, NotImplementedError):
        return True


def _check_entry_readonly(
    path: Path, st: os.stat_result, rel: str, kind: str, *, euid: int, ro_mount: bool, external_target: bool = False,
) -> list[str]:
    issues = [f"writable {kind}: {rel}"] if st.st_mode & (_GROUP_OTHER_WRITE if external_target else _WRITE_BITS) else []
    if not ro_mount and (euid == 0 or st.st_uid == euid):
        issues.append(f"{kind} owned by current user (can chmod +w): {rel}")
    if not ro_mount and _has_effective_write_access(path):
        issues.append(f"effective write access permitted (mode/ACL) on {kind}: {rel}")
    return issues


def _check_ancestor_dirs(target: Path, *, euid: int) -> list[str]:
    issues: list[str] = []
    for anc in target.parents:
        if _is_readonly_mount(anc):
            continue
        if (anc_st := _stat_result(anc)) is None:
            issues.append(f"unreadable parent directory: {anc}")
        else:
            issues.extend(_check_entry_readonly(anc, anc_st, str(anc), "parent directory", euid=euid, ro_mount=False, external_target=True))
        if len(issues) >= 20:
            return issues[:20]
    return issues


def _check_external_entry(path: Path, *, euid: int, label: str, expected_dev: int | None = None) -> list[str]:
    if (lst := _stat_result(path)) is None:
        return [f"unreadable {label}: {path}"]
    if stat.S_ISLNK(lst.st_mode):
        if (tst := _stat_result(path, follow=True)) is None or (resolved := _resolve_strict(path)) is None:
            return [f"broken {label} symlink: {path}"]
        ro = _is_readonly_mount(resolved)
        res = _check_entry_readonly(resolved, tst, str(resolved), label, euid=euid, ro_mount=ro, external_target=True)
        return res + ([] if ro else _check_ancestor_dirs(resolved, euid=euid))
    issues = [f"nested mount inside {label}: {path}"] if expected_dev is not None and lst.st_dev != expected_dev else []
    issues.extend(_check_entry_readonly(path, lst, str(path), label, euid=euid, ro_mount=_is_readonly_mount(path), external_target=True))
    return issues


def _walk_external_readonly(root: Path, *, euid: int, label: str, visited_dirs: set[tuple[int, int]] | None = None) -> list[str]:
    if (root_st := _stat_result(root)) is None:
        return [f"unreadable {label}: {root}"]
    visited = set() if visited_dirs is None else visited_dirs
    root_key = (root_st.st_dev, root_st.st_ino)
    if root_key in visited:
        return []
    visited.add(root_key)
    issues: list[str] = []
    root_dev = root_st.st_dev

    def _on_err(exc: OSError) -> None:
        if len(issues) < 20:
            issues.append(f"unreadable {label}: {exc.filename or exc}")

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_on_err):
        cur = Path(dirpath)
        issues.extend(_check_external_entry(cur, euid=euid, label=label, expected_dev=root_dev))
        for cand in (cur / n for n in dirnames if (cur / n).is_symlink()):
            issues.extend(_check_external_entry(cand, euid=euid, label=label))
            if (target := _resolve_strict(cand)) is not None and (tst := _stat_result(target)) is not None and stat.S_ISDIR(tst.st_mode):
                issues.extend(_walk_external_readonly(target, euid=euid, label=label, visited_dirs=visited))
        if len(issues) >= 20:
            return issues[:20]
        for fpath in (cur / n for n in filenames):
            issues.extend(_check_external_entry(fpath, euid=euid, label=label, expected_dev=root_dev))
            if len(issues) >= 20:
                return issues[:20]
    return issues


_MAX_PYVENV_CFG_BYTES = 65_536


def _read_pyvenv_cfg(cfg_path: Path) -> tuple[str | None, list[str]]:
    if (st := _stat_result(cfg_path)) is None:
        return None, ["missing pyvenv.cfg: cannot verify base Python installation"]
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, ["pyvenv.cfg must be a regular non-symlink file"]
    if st.st_size > _MAX_PYVENV_CFG_BYTES:
        return None, ["pyvenv.cfg exceeds maximum allowed size (65536 bytes)"]
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(cfg_path, flags)
    except (OSError, ValueError):
        return None, ["unreadable pyvenv.cfg"]
    try:
        with os.fdopen(fd, "rb") as handle:
            fst = os.fstat(handle.fileno())
            if not stat.S_ISREG(fst.st_mode) or fst.st_size > _MAX_PYVENV_CFG_BYTES:
                return None, ["pyvenv.cfg must be a regular bounded file"]
            raw = handle.read(_MAX_PYVENV_CFG_BYTES + 1)
    except (OSError, ValueError):
        return None, ["unreadable pyvenv.cfg"]
    if len(raw) > _MAX_PYVENV_CFG_BYTES:
        return None, ["pyvenv.cfg exceeds maximum allowed size (65536 bytes)"]
    try:
        return raw.decode("utf-8"), []
    except UnicodeDecodeError:
        return None, ["unreadable pyvenv.cfg"]


def _parse_pyvenv_major_minor(raw: str) -> tuple[int, int] | None:
    if (m := _PYVENV_VERSION_RE.match(raw.strip())) is None:
        return None
    return int(m.group(1)), int(m.group(2))


def _is_real_stdlib_dir(path: Path) -> bool:
    return (
        (os_st := _stat_result(path / "os.py", follow=True)) is not None and stat.S_ISREG(os_st.st_mode)
        and (site_st := _stat_result(path / "site.py", follow=True)) is not None and stat.S_ISREG(site_st.st_mode)
    )


def _derive_base_prefixes(
    parsed: Mapping[str, Path], venv_root: Path, *, euid: int, expected_mm: str | None = None,
) -> tuple[set[Path], list[str]]:
    prefixes = {parsed[k] for k in ("base-prefix", "base-exec-prefix") if k in parsed}
    if (home_dir := parsed.get("home")) is not None:
        base_dir = home_dir.parent if home_dir.name in ("bin", "Scripts") else home_dir
        prefixes.add(base_dir)
        if home_dir.name in ("bin", "Scripts") and base_dir.name == "libexec":
            prefixes.add(base_dir.parent)
    exe_candidates = [parsed["executable"]] if "executable" in parsed else []
    try:
        _, venv_py = _locate_venv_python(venv_root)
        if (resolved_py := _resolve_strict(venv_py)) is not None and not resolved_py.is_relative_to(venv_root):
            exe_candidates.append(resolved_py)
    except ExecutionSandboxError:
        pass
    for exe in exe_candidates:
        for parent in exe.parents:
            if parent.name in ("bin", "Scripts"):
                prefixes.add(parent.parent)
            if parent.parent.name == "Versions" and parent.parent.parent.name.endswith(".framework"):
                prefixes.add(parent)
                break
    expanded, issues = set(prefixes), []
    for prefix in sorted(prefixes):
        versions_dir = prefix / "Frameworks" / "Python.framework" / "Versions"
        if _stat_result(versions_dir) is None:
            continue
        issues.extend(_check_external_entry(versions_dir, euid=euid, label="base python framework"))
        if (r_versions := _resolve_strict(versions_dir)) is not None and not _is_readonly_mount(r_versions):
            issues.extend(_check_ancestor_dirs(r_versions, euid=euid))
        try:
            for entry in os.scandir(versions_dir):
                epath = Path(entry.path)
                if (resolved_ver := _resolve_strict(epath)) is None:
                    issues.append(f"unreadable base python framework: {epath}")
                elif resolved_ver.is_dir() and (expected_mm is None or entry.name == expected_mm or resolved_ver.name == expected_mm):
                    expanded.add(resolved_ver)
        except OSError as exc:
            issues.append(f"unreadable base python framework: {exc.filename or versions_dir}")
    return expanded, issues


def _scan_dir_prefixed(
    directory: Path, prefixes: tuple[str, ...], *, euid: int, label: str, walk_dirs: bool = False,
    seen: set[Path] | None = None, visited_dirs: set[tuple[int, int]] | None = None,
    expected_stdlib_name: str | None = None,
) -> tuple[list[str], int, int]:
    visited = set() if seen is None else seen
    walked = set() if visited_dirs is None else visited_dirs
    if (resolved_dir := _resolve_strict(directory)) is None or (dir_st := _stat_result(resolved_dir)) is None:
        return [f"unreadable {label}: {directory}"], 0, 0
    if resolved_dir in visited:
        return [], 0, 0
    visited.add(resolved_dir)
    issues = _check_external_entry(directory, euid=euid, label=label)
    matched_files = real_stdlib_count = 0
    try:
        entries = list(os.scandir(resolved_dir))
    except OSError as exc:
        return issues + [f"unreadable {label}: {exc.filename or resolved_dir}"], 0, 0
    for entry in entries:
        if not entry.name.lower().startswith(prefixes):
            continue
        epath = Path(entry.path)
        issues.extend(_check_external_entry(epath, euid=euid, label=label, expected_dev=None if epath.is_symlink() else dir_st.st_dev))
        r_epath = _resolve_strict(epath)
        if walk_dirs and r_epath is not None and r_epath.is_dir():
            if expected_stdlib_name is not None and entry.name.lower() == expected_stdlib_name and _is_real_stdlib_dir(r_epath):
                real_stdlib_count += 1
            if r_epath not in visited:
                visited.add(r_epath)
                issues.extend(_walk_external_readonly(r_epath, euid=euid, label=label, visited_dirs=walked))
        elif r_epath is not None and r_epath.is_file():
            matched_files += 1
        if len(issues) >= 20:
            return issues[:20], matched_files, real_stdlib_count
    return issues, matched_files, real_stdlib_count


def _check_pyvenv_base(venv_root: Path, *, euid: int) -> tuple[list[str], tuple[int, int] | None]:
    text, cfg_issues = _read_pyvenv_cfg(venv_root / "pyvenv.cfg")
    if text is None:
        return cfg_issues, None
    issues: list[str] = []
    parsed: dict[str, Path] = {}
    expected_ver: tuple[int, int] | None = None
    saw_version_key = False
    for line in text.splitlines():
        if not (stripped := line.strip()) or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, val = stripped.partition("=")
        k, raw = key.strip().lower(), val.strip()
        if k in ("version", "version_info"):
            saw_version_key = True
            if (parsed_ver := _parse_pyvenv_major_minor(raw)) is None:
                issues.append(f"invalid pyvenv.cfg {k}: {raw.replace(chr(0), '<NUL>') or '<empty>'}")
            elif expected_ver is not None and expected_ver != parsed_ver:
                issues.append(f"conflicting pyvenv.cfg version: {expected_ver[0]}.{expected_ver[1]} vs {parsed_ver[0]}.{parsed_ver[1]}")
            else:
                expected_ver = parsed_ver
            continue
        if k not in ("home", "base-prefix", "base-exec-prefix", "executable"):
            continue
        p = Path(raw) if raw and "\x00" not in raw else None
        if p is None or not p.is_absolute() or (resolved := _resolve_strict(p)) is None:
            issues.append(f"invalid pyvenv.cfg {k}: {raw.replace(chr(0), '<NUL>') or '<empty>'}")
            continue
        st = _stat_result(resolved)
        if st is None or not (stat.S_ISREG(st.st_mode) if k == "executable" else stat.S_ISDIR(st.st_mode)):
            issues.append(f"invalid pyvenv.cfg {k}: {raw}")
            continue
        parsed[k] = resolved
        ro = _is_readonly_mount(resolved)
        issues.extend(_check_entry_readonly(resolved, st, str(resolved), f"base python {k}", euid=euid, ro_mount=ro, external_target=True))
        if not ro:
            issues.extend(_check_ancestor_dirs(resolved, euid=euid))
        if len(issues) >= 20:
            return issues[:20], expected_ver
    if not parsed and not issues:
        return ["pyvenv.cfg is missing base Python path (home/base-prefix)"], expected_ver
    if expected_ver is None and not saw_version_key:
        issues.append("pyvenv.cfg is missing Python version (version/version_info)")
    expected_mm = f"{expected_ver[0]}.{expected_ver[1]}" if expected_ver is not None else None
    expected_stdlib_name = f"python{expected_mm}" if expected_mm is not None else None
    seen_dirs: set[Path] = set()
    walked_dirs: set[tuple[int, int]] = set()
    verified_exec = "executable" in parsed
    verified_stdlib = False
    if (home_dir := parsed.get("home")) is not None:
        h_issues, h_files, _ = _scan_dir_prefixed(home_dir, ("python",), euid=euid, label="base python binary", seen=seen_dirs, visited_dirs=walked_dirs)
        issues.extend(h_issues)
        verified_exec = verified_exec or h_files > 0
    derived_prefixes, fw_issues = _derive_base_prefixes(parsed, venv_root, euid=euid, expected_mm=expected_mm)
    issues.extend(fw_issues)
    for prefix in sorted(derived_prefixes):
        if prefix != home_dir:
            issues.extend(_check_external_entry(prefix, euid=euid, label="base python prefix"))
            if not _is_readonly_mount(prefix):
                issues.extend(_check_ancestor_dirs(prefix, euid=euid))
        for bin_sub in ("bin", "Scripts"):
            if _stat_result(bdir := prefix / bin_sub) is not None:
                b_issues, b_files, _ = _scan_dir_prefixed(bdir, ("python",), euid=euid, label="base python binary", seen=seen_dirs, visited_dirs=walked_dirs)
                issues.extend(b_issues)
                verified_exec = verified_exec or b_files > 0
        if _stat_result(win_lib := prefix / "Lib") is not None:
            issues.extend(_check_external_entry(win_lib, euid=euid, label="base python stdlib"))
            if (r_win := _resolve_strict(win_lib)) is not None and r_win.is_dir():
                if os.name == "nt" and expected_ver is not None and _is_real_stdlib_dir(r_win):
                    verified_stdlib = True
                if r_win not in seen_dirs:
                    seen_dirs.add(r_win)
                    issues.extend(_walk_external_readonly(r_win, euid=euid, label="base python stdlib", visited_dirs=walked_dirs))
        for lib_sub in ("lib", "lib64"):
            if _stat_result(ldir := prefix / lib_sub) is not None:
                l_issues, _, l_dirs = _scan_dir_prefixed(ldir, ("python", "libpython"), euid=euid, label="base python stdlib", walk_dirs=True, seen=seen_dirs, visited_dirs=walked_dirs, expected_stdlib_name=expected_stdlib_name)
                issues.extend(l_issues)
                verified_stdlib = verified_stdlib or l_dirs > 0
        if len(issues) >= 20:
            return issues[:20], expected_ver
    if not verified_exec:
        issues.append("unable to locate and verify base Python executable")
    if not verified_stdlib:
        ver_label = f" {expected_mm}" if expected_mm else ""
        issues.append(f"unable to locate and verify base Python{ver_label} standard library")
    return issues[:20], expected_ver


def _check_venv_permissions(venv_root: Path) -> tuple[list[str], tuple[int, int] | None]:
    if os.name == "nt" or not hasattr(os, "geteuid"):
        return ["POSIX read-only permission verification is unsupported on this platform"], None
    if (root_st := _stat_result(venv_root)) is None:
        return ["unreadable directory: ."], None
    issues: list[str] = []
    euid, root_ro, root_dev = os.geteuid(), _is_readonly_mount(venv_root), root_st.st_dev
    if not root_ro:
        issues.extend(_check_ancestor_dirs(venv_root, euid=euid))
    base_issues, expected_ver = _check_pyvenv_base(venv_root, euid=euid)
    issues.extend(base_issues)
    if len(issues) >= 20:
        return issues[:20], expected_ver

    def _on_walk_error(exc: OSError) -> None:
        if len(issues) < 20:
            issues.append(f"unreadable directory: {exc.filename or exc}")

    for dirpath, dirnames, filenames in os.walk(venv_root, followlinks=False, onerror=_on_walk_error):
        cur = Path(dirpath)
        rel_dir = str(cur.relative_to(venv_root))
        if (st := _stat_result(cur)) is None:
            issues.append(f"unreadable directory: {rel_dir}")
            continue
        if st.st_dev != root_dev:
            issues.append(f"nested mount inside venv: {rel_dir}")
        issues.extend(_check_entry_readonly(cur, st, rel_dir, "directory", euid=euid, ro_mount=_is_readonly_mount(cur)))
        for cand in (cur / n for n in dirnames if (cur / n).is_symlink()):
            if (resolved_dir := _resolve_strict(cand)) is None:
                issues.append(f"broken symlink directory: {cand.relative_to(venv_root)}")
            elif not resolved_dir.is_relative_to(venv_root):
                issues.append(f"symlinked directory escapes venv: {cand.relative_to(venv_root)}")
        if len(issues) >= 20:
            return issues[:20], expected_ver
        for fpath in (cur / n for n in filenames):
            rel_file = str(fpath.relative_to(venv_root))
            if (lst := _stat_result(fpath)) is None:
                issues.append(f"unreadable file: {rel_file}")
            elif stat.S_ISLNK(lst.st_mode):
                if (tst := _stat_result(fpath, follow=True)) is None or (resolved := _resolve_strict(fpath)) is None:
                    issues.append(f"broken symlink: {rel_file}")
                else:
                    ext, target_ro = not resolved.is_relative_to(venv_root), _is_readonly_mount(resolved)
                    if not ext and tst.st_dev != root_dev:
                        issues.append(f"nested mount inside venv: {rel_file}")
                    issues.extend(_check_entry_readonly(resolved, tst, rel_file, "symlink target", euid=euid, ro_mount=target_ro, external_target=ext))
                    if ext and not target_ro:
                        issues.extend(_check_ancestor_dirs(resolved, euid=euid))
            else:
                if lst.st_dev != root_dev:
                    issues.append(f"nested mount inside venv: {rel_file}")
                issues.extend(_check_entry_readonly(fpath, lst, rel_file, "file", euid=euid, ro_mount=_is_readonly_mount(fpath)))
            if len(issues) >= 20:
                return issues[:20], expected_ver
    return issues, expected_ver


def _probe_python(py_exe: Path, *, expected_version: tuple[int, int] | None = None) -> tuple[str | None, bool, bool, bool, list[str]]:
    probe_env = {"PATH": os.pathsep.join(DEFAULT_SAFE_PATH_DIRS), "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8"}
    proc = subprocess.run([str(py_exe), "-I", "-B", "-c", _PROBE_CODE], env=probe_env, capture_output=True, text=True, timeout=10, check=False)
    if proc.returncode != 0:
        return None, False, False, False, [f"python probe exited with status {proc.returncode}"]
    data = json.loads(proc.stdout)
    if len(parts := tuple(int(x) for x in data["version"][:3])) < 2:
        raise ValueError("malformed python version")
    py_ver, ver_ok = ".".join(map(str, parts)), parts[:2] >= MIN_PYTHON_VERSION
    pytest_ok, unittest_ok = bool(data.get("pytest")), bool(data.get("unittest"))
    issues = ([] if ver_ok else [f"python version {py_ver} is below 3.12"]) + ([] if (pytest_ok or unittest_ok) else ["no supported test runner (pytest or unittest) available"])
    if expected_version is not None and parts[:2] != expected_version:
        ver_ok = False
        issues.append(f"python probe version {parts[0]}.{parts[1]} does not match pyvenv.cfg version {expected_version[0]}.{expected_version[1]}")
    return py_ver, ver_ok, pytest_ok, unittest_ok, issues


def verify_readonly_sandbox(venv_dir: Path) -> SandboxHealthReport:
    """Verify Python >= 3.12, strict read-only permissions/ownership, and test runner availability."""
    try:
        venv_root = _validate_dir(venv_dir, "venv_dir")
    except ExecutionSandboxError as exc:
        return SandboxHealthReport(SANDBOX_HEALTH_SCHEMA, False, str(venv_dir), None, None, False, False, False, False, (str(exc),))
    issues, expected_ver = _check_venv_permissions(venv_root)
    readonly_ok, py_exe, py_ver, ver_ok, pytest_ok, unittest_ok = not issues, None, None, False, False, False
    try:
        _, py_exe = _locate_venv_python(venv_root)
        if readonly_ok:
            py_ver, ver_ok, pytest_ok, unittest_ok, probe_issues = _probe_python(py_exe, expected_version=expected_ver)
            issues.extend(probe_issues)
    except (ExecutionSandboxError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        issues.append(str(exc))
    healthy = bool(py_exe and ver_ok and readonly_ok and (pytest_ok or unittest_ok) and not issues)
    return SandboxHealthReport(SANDBOX_HEALTH_SCHEMA, healthy, str(venv_root), str(py_exe) if py_exe else None, py_ver, ver_ok, readonly_ok, pytest_ok, unittest_ok, tuple(issues))


def render_sandbox_dockerfile_snippet(
    *, python_version: str = "3.12", node_major: int | None = None, requirements_file: str = "requirements-audit.txt",
) -> str:
    """Render a reproducible, non-root, read-only-venv Linux container layer snippet."""
    if type(python_version) is not str or python_version not in _PYTHON_IMAGES:
        raise ExecutionSandboxError("python_version must be one of: 3.12, 3.13, 3.14")
    if node_major is not None and (type(node_major) is not int or node_major not in _NODE_IMAGES):
        raise ExecutionSandboxError("node_major must be 20, 22, or None")
    if type(requirements_file) is not str or requirements_file.startswith("-") or not _SAFE_REL_PATH_RE.fullmatch(requirements_file) or any(p in ("", ".", "..") for p in requirements_file.split("/")):
        raise ExecutionSandboxError("requirements_file must be a safe relative path")
    node_stage = f"FROM {_NODE_IMAGES[node_major]} AS node-toolchain\n\n" if node_major is not None else ""
    node_copy = (
        "COPY --from=node-toolchain --chown=root:root /usr/local/bin/node /usr/local/bin/node\n"
        "COPY --from=node-toolchain --chown=root:root /usr/local/lib/node_modules /usr/local/lib/node_modules\n"
        "RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && chmod 0555 /usr/local/bin/node && chmod -R a-w /usr/local/lib/node_modules\n"
    ) if node_major is not None else ""
    return (
        "# syntax=docker/dockerfile:1.7\n"
        "# Pin base images by @sha256:<digest> for air-gapped or strict reproducible builds.\n"
        f"# Provision {requirements_file} from a trusted default-branch checkout before `docker build`:\n"
        f"#   uv pip compile pyproject.toml --extra test -o {requirements_file}\n"
        f"{node_stage}FROM {_PYTHON_IMAGES[python_version]} AS audit-sandbox\nARG CODE_MOWER_UID=10001\nARG CODE_MOWER_GID=10001\n"
        'ENV PYTHONDONTWRITEBYTECODE=1 PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1 UV_OFFLINE=1 npm_config_offline=true VIRTUAL_ENV=/opt/audit-venv PATH="/opt/audit-venv/bin:/usr/local/bin:/usr/bin:/bin" TMPDIR=/tmp\n'
        f"COPY {json.dumps([requirements_file, '/tmp/requirements-audit.txt'])}\n"
        'RUN python -m venv /opt/audit-venv && PIP_NO_INDEX=0 /opt/audit-venv/bin/pip install --no-cache-dir -r /tmp/requirements-audit.txt && rm -f /tmp/requirements-audit.txt && chown -R root:root /opt/audit-venv && chmod -R a-w /opt/audit-venv && groupadd --gid "${CODE_MOWER_GID}" --system codemower && useradd --uid "${CODE_MOWER_UID}" --gid "${CODE_MOWER_GID}" --system --no-create-home --shell /bin/sh codemower\n'
        f"{node_copy}USER ${{CODE_MOWER_UID}}:${{CODE_MOWER_GID}}\nWORKDIR /workspace\n"
    )
