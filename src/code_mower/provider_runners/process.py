"""Shared subprocess environment helpers for provider-runner wrappers."""

from __future__ import annotations

import os
import sys
import warnings
from pathlib import Path
from typing import Iterable, Mapping


DEFAULT_HOME_ENV_KEYS = ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")


def venv_has_python(venv_root: Path) -> bool:
    """Return True when ``venv_root/bin`` contains ``python3`` or ``python``."""
    venv_bin = venv_root / "bin"
    try:
        return (venv_bin / "python3").is_file() or (venv_bin / "python").is_file()
    except (OSError, RuntimeError):
        return False


def active_python_venv_path(
    *, executable: str | Path | None = None, prefix: str | None = None, base_prefix: str | None = None,
) -> Path | None:
    """Return the active Python venv root when running inside a venv with ``bin/python3``."""
    eff_prefix = sys.prefix if prefix is None else prefix
    eff_base = sys.base_prefix if base_prefix is None else base_prefix
    raw_exe = sys.executable if executable is None else executable
    if not eff_prefix or eff_prefix == eff_base or not raw_exe:
        return None
    bin_dir = Path(raw_exe).parent
    try:
        if not (bin_dir / "python3").is_file() or str(bin_dir.parent) in ("", "."):
            return None
        return bin_dir.parent.resolve()
    except (OSError, RuntimeError):
        return None


def _resolve_for_trust_check(path: Path, *, require_exists: bool = False) -> Path:
    """Resolve ``path`` with ``strict=True`` so symlink loops fail on Python 3.12+ and 3.13+."""
    try:
        return path.resolve(strict=True)
    except FileNotFoundError:
        if require_exists or path.is_symlink():
            raise
        return path.resolve(strict=False)


def _path_within_any(candidate: Path, untrusted_roots: Iterable[Path], *, require_exists: bool = False) -> bool:
    try:
        cand_forms = (
            Path(os.path.abspath(str(candidate))),
            _resolve_for_trust_check(candidate, require_exists=require_exists),
        )
    except (OSError, RuntimeError):
        return True
    for root in untrusted_roots:
        if not str(root).strip():
            continue
        try:
            root_forms = (Path(os.path.abspath(str(root))), _resolve_for_trust_check(root))
        except (OSError, RuntimeError):
            return True
        if any(c == r or c.is_relative_to(r) for c in cand_forms for r in root_forms):
            return True
    return False


def _venv_within_untrusted(candidate: Path, untrusted_roots: Iterable[Path]) -> bool:
    """Return True if ``candidate``, its ``bin`` dir, or any entry inside ``bin`` resolves inside ``untrusted_roots``."""
    roots = tuple(untrusted_roots)
    if not roots:
        return False
    if _path_within_any(candidate, roots) or _path_within_any(candidate / "bin", roots):
        return True
    try:
        bin_dir = _resolve_for_trust_check(candidate) / "bin"
    except (OSError, RuntimeError):
        return True
    if _path_within_any(bin_dir, roots):
        return True
    if bin_dir.is_dir():
        try:
            with os.scandir(bin_dir) as entries:
                for entry in entries:
                    if _path_within_any(Path(entry.path), roots, require_exists=True):
                        return True
        except (OSError, RuntimeError):
            return True
    return False


def _host_audit_runner_venv_path(env: Mapping[str, str] | None) -> Path | None:
    home_dir = (env.get("HOME", "") if env is not None else "").strip()
    if not home_dir:
        return None
    candidate = Path(home_dir) / ".local" / "share" / "code-mower" / "audit-runner-venv"
    try:
        if not candidate.exists():
            return None
        abs_candidate = candidate.resolve()
        return abs_candidate if venv_has_python(abs_candidate) else None
    except (OSError, RuntimeError):
        return None


def _warn_rejected_venv(source: str, raw_path: object, reason: str) -> None:
    print(
        f"warning: ignoring {source} ({raw_path}): {reason}. "
        "Choose a trusted host-side venv outside the audited checkout.",
        file=sys.stderr,
        flush=True,
    )


def resolve_reviewer_venv_path(
    explicit_venv: Path | None = None,
    *,
    untrusted_roots: Iterable[Path] = (),
    disable_venv: bool = False,
    env: Mapping[str, str] | None = None,
    env_var_names: Iterable[str] = ("CODEX_AUDIT_VENV_PATH",),
    include_active_venv: bool = True,
) -> Path | None:
    """Resolve a trusted host-side Python venv outside ``untrusted_roots``."""
    roots = tuple(untrusted_roots)
    if explicit_venv is not None:
        try:
            candidate = explicit_venv.expanduser()
        except (OSError, RuntimeError) as exc:
            _warn_rejected_venv("explicit --venv-path", explicit_venv, f"could not expand path ({exc})")
            return None
        if _venv_within_untrusted(candidate, roots):
            _warn_rejected_venv("explicit --venv-path", explicit_venv, "path is inside an untrusted audited checkout")
            return None
        return candidate
    if disable_venv:
        return None
    if env is not None:
        for var_name in env_var_names:
            if var_name not in env:
                continue
            raw_value = env.get(var_name, "").strip()
            if not raw_value:
                return None
            try:
                candidate = Path(raw_value).expanduser()
            except (OSError, RuntimeError) as exc:
                _warn_rejected_venv(var_name, raw_value, f"could not expand path ({exc})")
                return None
            if _venv_within_untrusted(candidate, roots):
                _warn_rejected_venv(var_name, raw_value, "path is inside an untrusted audited checkout")
                return None
            return candidate
    if include_active_venv:
        for resolver in (active_python_venv_path, lambda: _host_audit_runner_venv_path(env)):
            try:
                candidate = resolver()
            except (OSError, RuntimeError):
                continue
            if candidate is not None and not _venv_within_untrusted(candidate, roots):
                return candidate
    return None


def prepend_venv_to_env(
    env: dict[str, str],
    venv_path: Path | None,
    *,
    untrusted_roots: Iterable[Path] = (),
    warn_missing: bool = False,
) -> dict[str, str]:
    """Prepend ``<venv>/bin`` to ``env['PATH']`` and export ``VIRTUAL_ENV`` when valid."""
    roots = tuple(untrusted_roots)
    if roots:
        rejected_venv_bins: list[Path] = []
        inherited_venv = env.get("VIRTUAL_ENV")
        if inherited_venv and (not os.path.isabs(inherited_venv) or _venv_within_untrusted(Path(inherited_venv), roots)):
            env.pop("VIRTUAL_ENV", None)
            venv_p = Path(inherited_venv)
            rejected_venv_bins.append(venv_p / "bin")
            try:
                rejected_venv_bins.append(venv_p.resolve() / "bin")
            except (OSError, RuntimeError):
                pass
        blocked_path_roots = (*roots, *rejected_venv_bins)
        existing_path = env.get("PATH") or ""
        safe_entries = [
            entry for entry in existing_path.split(os.pathsep)
            if entry and os.path.isabs(entry) and not _path_within_any(Path(entry), blocked_path_roots)
        ]
        if safe_entries:
            env["PATH"] = os.pathsep.join(safe_entries)
        else:
            default_entries = [
                entry for entry in os.defpath.split(os.pathsep)
                if entry and os.path.isabs(entry) and not _path_within_any(Path(entry), blocked_path_roots)
            ]
            env["PATH"] = os.pathsep.join(default_entries) if default_entries else "/usr/bin:/bin"
    if venv_path is None or str(venv_path) in ("", "."):
        return env
    try:
        expanded = venv_path.expanduser()
    except (OSError, RuntimeError) as exc:
        if warn_missing:
            _warn_rejected_venv("reviewer venv", venv_path, f"could not expand path ({exc})")
        return env
    if _venv_within_untrusted(expanded, roots):
        if warn_missing:
            _warn_rejected_venv("reviewer venv", venv_path, "path is inside an untrusted audited checkout")
        return env
    try:
        abs_venv = expanded.resolve()
    except (OSError, RuntimeError):
        return env
    bin_dir = abs_venv / "bin"
    if _path_within_any(bin_dir, roots):
        return env
    if not venv_has_python(abs_venv):
        if warn_missing:
            warnings.warn(
                f"venv path {abs_venv} has no bin/python3 or bin/python; leaving subprocess environment unchanged",
                RuntimeWarning,
                stacklevel=2,
            )
        return env
    venv_bin = str(bin_dir)
    env["VIRTUAL_ENV"] = str(abs_venv)
    existing_path = env.get("PATH", "")
    if not existing_path:
        env["PATH"] = venv_bin
    elif existing_path.split(os.pathsep)[0] != venv_bin:
        env["PATH"] = f"{venv_bin}{os.pathsep}{existing_path}"
    env.pop("PYTHONHOME", None)
    return env


def _stringify_env_value(value: object) -> str:
    if isinstance(value, Path):
        return str(value)
    return str(value)


def build_allowlisted_child_env(
    allowlist: Iterable[str],
    *,
    exclude_env: Iterable[str] = (),
    extra_env: Mapping[str, object | None] | None = None,
    home_env: Mapping[str, object] | None = None,
    preserve_ambient_home: bool = False,
    ambient_home_keys: Iterable[str] = DEFAULT_HOME_ENV_KEYS,
) -> dict[str, str]:
    """Build a minimal child environment for provider subprocesses.

    ``allowlist`` controls which ambient variables are copied. ``exclude_env``
    lets a caller suppress allowlisted values for negative-path tests. Provider
    wrappers can pass ``home_env`` for deterministic isolated HOME/XDG paths, or
    set ``preserve_ambient_home`` to copy selected home/config variables from
    the ambient process instead. ``extra_env`` is applied last and ignores
    ``None`` values, so explicit provider keys can override ambient values.
    """

    excluded = set(exclude_env)
    child_env = {
        key: value
        for key in allowlist
        if key not in excluded and (value := os.environ.get(key))
    }
    if preserve_ambient_home:
        for key in ambient_home_keys:
            if key not in excluded and (value := os.environ.get(key)):
                child_env[key] = value
    elif home_env:
        for key, value in home_env.items():
            if key not in excluded:
                child_env[key] = _stringify_env_value(value)

    if extra_env:
        for key, value in extra_env.items():
            if value is not None:
                child_env[key] = _stringify_env_value(value)

    return child_env
