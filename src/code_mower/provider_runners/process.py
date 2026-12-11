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
    return (venv_bin / "python3").is_file() or (venv_bin / "python").is_file()


def active_python_venv_path(
    *,
    executable: str | Path | None = None,
    prefix: str | None = None,
    base_prefix: str | None = None,
) -> Path | None:
    """Return the active Python venv root when running inside a venv with ``bin/python3``."""
    eff_prefix = sys.prefix if prefix is None else prefix
    eff_base = sys.base_prefix if base_prefix is None else base_prefix
    if not eff_prefix or eff_prefix == eff_base:
        return None
    raw_exe = sys.executable if executable is None else executable
    if not raw_exe:
        return None
    # Keep the symlink directory inside the venv rather than resolving the python binary target.
    bin_dir = Path(raw_exe).parent
    if not (bin_dir / "python3").is_file():
        return None
    venv_root = bin_dir.parent
    if str(venv_root) in ("", "."):
        return None
    return venv_root.resolve()


def resolve_reviewer_venv_path(
    explicit_venv: Path | None = None,
    *,
    local_repo: Path | None = None,
    disable_venv: bool = False,
    env: Mapping[str, str] | None = None,
    env_var_names: Iterable[str] = ("CODEX_AUDIT_VENV_PATH",),
    include_active_venv: bool = True,
) -> Path | None:
    """Resolve the Python venv to prepend to reviewer subprocess PATH."""
    if explicit_venv is not None:
        return explicit_venv
    if disable_venv:
        return None
    if env is not None:
        for var_name in env_var_names:
            if var_name not in env:
                continue
            raw_value = env.get(var_name, "").strip()
            if not raw_value:
                return None
            return Path(raw_value).expanduser()
    if local_repo is not None:
        candidate = (local_repo / ".venv").resolve()
        if venv_has_python(candidate):
            return candidate
    if include_active_venv:
        return active_python_venv_path()
    return None


def prepend_venv_to_env(
    env: dict[str, str],
    venv_path: Path | None,
    *,
    warn_missing: bool = False,
) -> dict[str, str]:
    """Prepend ``<venv>/bin`` to ``env['PATH']`` and export ``VIRTUAL_ENV`` when valid."""
    if venv_path is None or str(venv_path) in ("", "."):
        return env
    abs_venv = venv_path.resolve()
    if not venv_has_python(abs_venv):
        if warn_missing:
            warnings.warn(
                f"venv path {abs_venv} has no bin/python3 or bin/python; "
                "leaving subprocess environment unchanged",
                RuntimeWarning,
                stacklevel=2,
            )
        return env
    venv_bin = str(abs_venv / "bin")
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
