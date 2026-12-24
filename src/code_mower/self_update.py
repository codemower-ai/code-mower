"""Self-update helper for packaged Code Mower CLI installations (#1220)."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shlex
import shutil
import site
import ssl
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

from . import __version__, file_locks
from .agent_rules import AGENT_RULES_PATH

PACKAGE_NAME, PYPI_JSON_URL, SCHEMA_VERSION = "code-mower", "https://pypi.org/pypi/code-mower/json", "code_mower.selfUpdate.v1"
DEFAULT_HTTP_TIMEOUT, INSTALLER_TIMEOUT, VERIFY_TIMEOUT, MAX_PYPI_BYTES = 10.0, 300.0, 15.0, 10 * 1024 * 1024
VERSION_RE, VERSION_TOKEN_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}(?:[a-zA-Z0-9._-]+)?\Z"), re.compile(r"code-mower\s+([0-9]+(?:\.[0-9]+){1,3}(?:[a-zA-Z0-9._-]+)?)(?=$|\s)")
_PEP440_RE = re.compile(
    r"^(?:(?P<epoch>[0-9]+)!)?(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_.]?(?P<pre_l>alpha|beta|preview|pre|rc|a|b|c)[-_.]?(?P<pre_n>[0-9]+)?)?"
    r"(?:(?:-(?P<post_n1>[0-9]+))|(?:[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?))?"
    r"(?:[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>[0-9]+)?)?\Z",
    re.IGNORECASE,
)
_PRE_RANK = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "pre": 2, "preview": 2, "rc": 2}
_EXTRA_RE, _SUFFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z"), re.compile(r"^[A-Za-z0-9._-]{1,64}\Z")
_UV_ALLOWED_KEYS = frozenset({"requirements", "entrypoints", "python", "options"})
_UV_REQ_ALLOWED_KEYS = frozenset({"name", "specifier", "extras", "marker"})
_REQ_EXTRA_RE, _REQ_NAME_RE = re.compile(r"""\bextra\s*==\s*['"]([A-Za-z0-9._-]+)['"]"""), re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_SPEC_EXTRAS_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*\[([^\]]+)\]")
_UV_PLAIN_SPEC_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[A-Za-z0-9._,\s-]+\])?(?:\s*(?:==|>=|<=|~=|!=|>|<)[^\s;/@\\]+)?\s*\Z")
_PIPX_PLAIN_SPEC_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?:\s*\[\s*[A-Za-z0-9._-]+(?:\s*,\s*[A-Za-z0-9._-]+)*\s*\])?"
    r"(?:\s*==\s*([A-Za-z0-9._!-]+))?\s*\Z"
)
_PIPX_BENIGN_VENV_ARGS = frozenset({"--without-pip"})
_PIPX_PRESERVED_PIP_ARGS = frozenset({"--no-cache-dir"})
REPO_WORKFLOWS_NOTE = "Repo workflows are upgraded centrally via `code-mower upgrade`; client agents must NOT open repo workflow PRs."


class SelfUpdateError(RuntimeError):
    """Raised when self-update validation, lookup, or execution cannot proceed."""


@dataclass(frozen=True)
class InstallInfo:
    method: str  # "uv" | "pipx" | "pip" | "editable" | "unmanaged"
    executable: str
    reason: str
    direct_url: str | None = None
    installer_marker: str | None = None
    editable: bool = False


def _parse_version(raw: str) -> tuple[int, tuple[int, ...], tuple[int, int], tuple[int, int], tuple[int, int]]:
    """Pure-stdlib PEP 440 version parser returning a canonical comparison key."""
    m = _PEP440_RE.fullmatch(raw) if isinstance(raw, str) and raw else None
    if not m:
        raise ValueError(f"invalid PEP 440 version: {raw!r}")
    rel = [int(p) for p in m.group("release").split(".")]
    while len(rel) > 1 and rel[-1] == 0:
        rel.pop()
    pre_l = m.group("pre_l")
    post_raw = m.group("post_n1") if m.group("post_n1") is not None else (m.group("post_n2") or "0" if m.group("post_l") else None)
    dev_raw = (m.group("dev_n") or "0") if m.group("dev_l") else None
    pre_key = (-1, 0) if (pre_l is None and post_raw is None and dev_raw is not None) else ((_PRE_RANK[pre_l.lower()], int(m.group("pre_n") or 0)) if pre_l else (3, 0))
    return (int(m.group("epoch") or 0), tuple(rel), pre_key, (0, 0) if post_raw is None else (1, int(post_raw)), (1, 0) if dev_raw is None else (0, int(dev_raw)))


def validate_version(raw: str) -> str:
    """Validate a PyPI version string against the strict allowlist and PEP 440."""
    if not isinstance(raw, str) or not raw or len(raw) > 64 or not VERSION_RE.fullmatch(raw):
        raise ValueError(f"invalid version specifier: {raw!r}")
    _parse_version(raw)
    return raw


def _norm_pkg(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _path_under(path: Path, base: str | None) -> bool:
    if not base:
        return False
    for fn in (lambda p: Path(os.path.abspath(str(p))), lambda p: Path(p).resolve(strict=True)):
        try:
            if fn(path).is_relative_to(fn(base)):
                return True
        except (OSError, ValueError):
            continue
    return False


def _parse_direct_url(raw: str | None) -> tuple[str | None, bool]:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip() else None
    except json.JSONDecodeError:
        return None, False
    return ((parsed["url"] if isinstance(parsed.get("url"), str) else None), (isinstance(parsed.get("dir_info"), dict) and parsed["dir_info"].get("editable") is True)) if isinstance(parsed, dict) else (None, False)


def _read_tool_meta(method: str, venv_root: Path) -> dict[str, Any] | None:
    try:
        data = tomllib.loads((venv_root / "uv-receipt.toml").read_text(encoding="utf-8")).get("tool") if method == "uv" else json.loads((venv_root / "pipx_metadata.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, tomllib.TOMLDecodeError, AttributeError):
        return None


def _req_pkg_name(req: Any) -> str | None:
    if isinstance(req, dict) and isinstance(req.get("name"), str):
        return _norm_pkg(req["name"])
    return _norm_pkg(m.group(1)) if isinstance(req, str) and (m := _REQ_NAME_RE.match(req)) else None


def _tool_owned(method: str, venv_root: Path) -> bool:
    if method == "uv":
        if (venv_root / "uv-receipt.toml").is_file() or venv_root.is_dir():
            reqs = (_read_tool_meta("uv", venv_root) or {}).get("requirements")
            return isinstance(reqs, list) and bool(reqs) and _req_pkg_name(reqs[0]) == PACKAGE_NAME
        return _norm_pkg(venv_root.name) == PACKAGE_NAME
    if (venv_root / "pipx_metadata.json").is_file() or venv_root.is_dir():
        main_pkg = (_read_tool_meta("pipx", venv_root) or {}).get("main_package")
        pkg = main_pkg.get("package") if isinstance(main_pkg, dict) else None
        return isinstance(pkg, str) and _norm_pkg(pkg) == PACKAGE_NAME
    return _norm_pkg(venv_root.name).startswith(PACKAGE_NAME)


def _uv_tool_bin_dir(venv_root: Path) -> str:
    entrypoints = (_read_tool_meta("uv", venv_root) or {}).get("entrypoints")
    if not isinstance(entrypoints, list) or not entrypoints:
        raise SelfUpdateError("cannot self-update: uv-receipt.toml entrypoints are missing or invalid")
    bin_dirs: set[str] = set()
    for ep in entrypoints:
        install_path = ep.get("install-path") if isinstance(ep, dict) else None
        if not isinstance(install_path, str) or not install_path.strip() or not Path(install_path).parent.is_dir():
            raise SelfUpdateError(f"cannot self-update: uv-receipt.toml entrypoint install-path is invalid: {install_path!r}")
        bin_dirs.add(str(Path(install_path).parent.resolve()))
    if len(bin_dirs) != 1:
        raise SelfUpdateError("cannot self-update: uv-receipt.toml entrypoints span multiple bin directories")
    return next(iter(bin_dirs))


def _detect_pipx_suffix(info: InstallInfo) -> str | None:
    main_pkg = (_read_tool_meta("pipx", Path(info.executable).parent.parent) or {}).get("main_package") if info.method == "pipx" else None
    raw = main_pkg.get("suffix") if isinstance(main_pkg, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    if not _SUFFIX_RE.fullmatch(raw):
        raise SelfUpdateError(f"unsupported pipx suffix in metadata: {raw!r}")
    return raw


def _dist_installed(name: str) -> bool:
    try:
        metadata.distribution(name)
        return True
    except metadata.PackageNotFoundError:
        return False


def detect_installation(*, executable: str | Path | None = None, dist: metadata.Distribution | None = None, env: Mapping[str, str] | None = None) -> InstallInfo:
    """Detect how the active `code-mower` CLI was installed without guessing."""
    exe_str = str(executable if executable is not None else sys.executable)
    exe_path, env_map = Path(exe_str), (os.environ if env is None else env)
    if dist is None:
        try:
            dist = metadata.distribution(PACKAGE_NAME)
        except metadata.PackageNotFoundError:
            return InstallInfo("unmanaged", exe_str, "package metadata not found (unmanaged source checkout)")
    raw_inst = dist.read_text("INSTALLER")
    installer = (raw_inst.strip().lower() or None) if isinstance(raw_inst, str) else None
    direct_url, is_editable = _parse_direct_url(dist.read_text("direct_url.json"))
    if is_editable:
        return InstallInfo("editable", exe_str, "editable source install (PEP 610 direct_url.json)", direct_url, installer, True)
    parts, venv_root = tuple(p.lower() for p in exe_path.parts), exe_path.parent.parent
    pairs = set(zip(parts, parts[1:], strict=False))
    if ("uv", "tools") in pairs or _path_under(exe_path, env_map.get("UV_TOOL_DIR")) or (venv_root / "uv-receipt.toml").is_file():
        return InstallInfo("uv", exe_str, "detected uv tool environment", direct_url, installer) if _tool_owned("uv", venv_root) else InstallInfo("unmanaged", exe_str, "uv tool environment is not owned by code-mower", direct_url, installer)
    pipx_venvs = env_map.get("PIPX_LOCAL_VENVS") or (str(Path(env_map["PIPX_HOME"]) / "venvs") if env_map.get("PIPX_HOME") else None)
    pipx_global = str(Path(env_map["PIPX_GLOBAL_HOME"]) / "venvs") if env_map.get("PIPX_GLOBAL_HOME") else None
    if ("pipx", "venvs") in pairs or _path_under(exe_path, pipx_venvs) or _path_under(exe_path, pipx_global) or (venv_root / "pipx_metadata.json").is_file():
        return InstallInfo("pipx", exe_str, "detected pipx environment", direct_url, installer) if _tool_owned("pipx", venv_root) else InstallInfo("unmanaged", exe_str, "pipx environment is not owned by code-mower", direct_url, installer)
    if installer == "pip":
        return InstallInfo("pip", exe_str, "detected pip installation (INSTALLER=pip)", direct_url, installer)
    return InstallInfo("unmanaged", exe_str, "installed via uv outside uv tool directory" if installer == "uv" else f"unsupported or unknown installer ({installer or 'none'})", direct_url, installer)


def _detect_installed_extras(info: InstallInfo, *, dist: metadata.Distribution | None = None) -> tuple[str, ...]:
    """Detect installed optional extras for uv tool, pipx, or pip installations."""
    venv_root, found = Path(info.executable).parent.parent, []
    if info.method == "uv":
        reqs = (_read_tool_meta("uv", venv_root) or {}).get("requirements")
        for req in reqs if isinstance(reqs, list) else []:
            if isinstance(req, dict) and _norm_pkg(str(req.get("name", ""))) == PACKAGE_NAME and isinstance(req.get("extras"), list):
                found.extend(str(e).strip() for e in req["extras"])
            elif isinstance(req, str) and (m := _SPEC_EXTRAS_RE.match(req)) and _norm_pkg(m.group(1)) == PACKAGE_NAME:
                found.extend(p.strip() for p in m.group(2).split(","))
    elif info.method == "pipx" and isinstance((main_pkg := (_read_tool_meta("pipx", venv_root) or {}).get("main_package")), dict):
        if isinstance(main_pkg.get("package_or_url"), str) and (m := _SPEC_EXTRAS_RE.match(main_pkg["package_or_url"])) and _norm_pkg(m.group(1)) == PACKAGE_NAME:
            found.extend(p.strip() for p in m.group(2).split(","))
        if isinstance(main_pkg.get("extras"), list):
            found.extend(str(e).strip() for e in main_pkg["extras"])
    elif info.method == "pip" and (dist is not None or os.path.abspath(info.executable) == os.path.abspath(sys.executable)):
        try:
            requires = (dist.requires if dist is not None else metadata.requires(PACKAGE_NAME)) or []
        except metadata.PackageNotFoundError:
            requires = []
        by_extra: dict[str, set[str]] = {}
        for req in requires:
            if (em := _REQ_EXTRA_RE.search(req)) and (nm := _REQ_NAME_RE.match(req)):
                by_extra.setdefault(em.group(1).strip(), set()).add(nm.group(1))
        found.extend(ex for ex, pkgs in by_extra.items() if pkgs and all(_dist_installed(p) for p in pkgs))
    return tuple(sorted({e.lower() for e in found if _EXTRA_RE.fullmatch(e)}))


def _detect_pipx_is_global(info: InstallInfo, *, run: Callable[..., subprocess.CompletedProcess[str]], env: Mapping[str, str]) -> bool:
    venv_root = Path(info.executable).parent.parent

    def pipx_val(key: str) -> str | None:
        try:
            proc = run(["pipx", "environment", "--value", key], shell=False, capture_output=True, text=True, check=False, timeout=5.0)
            return ((proc.stdout or "").strip() or None) if proc.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None

    local_venvs = env.get("PIPX_LOCAL_VENVS") or (str(Path(env["PIPX_HOME"]) / "venvs") if env.get("PIPX_HOME") else pipx_val("PIPX_LOCAL_VENVS"))
    global_home = env.get("PIPX_GLOBAL_HOME") or ("/opt/pipx" if os.name != "nt" else None)
    if _path_under(venv_root, str(Path(global_home) / "venvs") if global_home else None) and not _path_under(venv_root, local_venvs):
        return True
    if _path_under(venv_root, local_venvs):
        return False
    if not env.get("PIPX_GLOBAL_HOME") and (alt := pipx_val("PIPX_GLOBAL_HOME")) and _path_under(venv_root, str(Path(alt) / "venvs")):
        return True
    raise SelfUpdateError(f"unable to determine pipx scope (user-local vs --global) for {venv_root}; set PIPX_HOME/PIPX_GLOBAL_HOME or upgrade manually with pipx")


def manual_update_guidance(info: InstallInfo) -> str:
    if info.method == "editable":
        return "Editable checkout detected: run `git pull` and reinstall (e.g. `python -m pip install -e .`)."
    return "Installed via uv outside `uv tool`: run `uv pip install --upgrade code-mower`." if info.installer_marker == "uv" else "Unmanaged installation: upgrade using the package manager or checkout that installed `code-mower`."


def _tool_python(info: InstallInfo, *, which: Callable[[str], str | None]) -> str:
    exe_path, venv_root, ver = Path(info.executable), Path(info.executable).parent.parent, f"{sys.version_info.major}.{sys.version_info.minor}"
    try:
        resolved, venv_resolved = exe_path.resolve(strict=True), venv_root.resolve(strict=True)
        if not resolved.is_relative_to(venv_resolved) and resolved.is_file():
            return str(resolved)
    except OSError:
        pass
    try:
        cfg = {k.strip().lower(): v.strip() for line in (venv_root / "pyvenv.cfg").read_text(encoding="utf-8").splitlines() if "=" in line for k, v in [line.split("=", 1)]}
    except OSError:
        cfg = {}
    cands = [Path(cfg[k]) for k in ("executable", "base-executable") if cfg.get(k)]
    if cfg.get("home"):
        cands.extend(Path(cfg["home"]) / n for n in (f"python{ver}", f"python{ver}.exe", exe_path.name, "python3", "python", "python.exe"))
    if os.path.abspath(info.executable) == os.path.abspath(sys.executable) and sys.base_prefix != sys.prefix:
        cands.extend(Path(sys.base_prefix) / rel for rel in (f"bin/python{ver}", f"python{ver}.exe", "bin/python3", "python.exe"))
    return next((str(c) for c in cands if c.is_file() and not _path_under(c, str(venv_root))), ver if info.method == "uv" else (which(f"python{ver}") or f"python{ver}"))


def _nonempty_pipx_args(raw: Any) -> list[str]:
    if raw is None: return []  # noqa: E701
    if isinstance(raw, str): return [raw.strip()] if raw.strip() else []  # noqa: E701
    return [item.strip() if isinstance(item, str) else str(item) for item in raw if (not isinstance(item, str) or item.strip())] if isinstance(raw, Sequence) else [str(raw)]


def build_update_command(
    info: InstallInfo, version: str, *, which: Callable[[str], str | None] | None = None, extras: Sequence[str] | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None, env: Mapping[str, str] | None = None,
) -> list[str]:
    """Return the exact version-pinned subprocess argv (`shell=False`) for the detected installer."""
    resolve, runner, env_map = (shutil.which if which is None else which), (subprocess.run if run is None else run), (os.environ if env is None else env)
    raw_extras = _detect_installed_extras(info) if extras is None else extras
    valid_extras = sorted({e.lower() for e in raw_extras if isinstance(e, str) and _EXTRA_RE.fullmatch(e)})
    spec = f"{PACKAGE_NAME}[{','.join(valid_extras)}]=={validate_version(version)}" if valid_extras else f"{PACKAGE_NAME}=={validate_version(version)}"
    if info.direct_url:
        raise SelfUpdateError(f"cannot self-update: {info.method} install uses a custom package source (direct_url.json); upgrade manually")
    venv_root = Path(info.executable).parent.parent
    if info.method in {"uv", "pipx"}:
        if not resolve(info.method):
            raise SelfUpdateError(f"`{info.method}` executable not found on PATH")
        meta_file, pipx_backend, preserved_pip_args = venv_root / ("uv-receipt.toml" if info.method == "uv" else "pipx_metadata.json"), None, []
        if meta_file.is_file():
            if not _tool_owned(info.method, venv_root):
                raise SelfUpdateError(f"cannot self-update: {info.method} environment is not owned by code-mower")
            tool = _read_tool_meta(info.method, venv_root) or {}
            if info.method == "uv":
                reqs = tool.get("requirements") or []
                if any(_req_pkg_name(r) != PACKAGE_NAME for r in reqs):
                    raise SelfUpdateError(f"cannot self-update: uv tool environment has custom --with dependencies; upgrade manually with `uv tool install --reinstall --refresh-package {PACKAGE_NAME} {spec} --with ...`")
                if any((isinstance(r, dict) and bool(set(r) - _UV_REQ_ALLOWED_KEYS)) or (isinstance(r, str) and not _UV_PLAIN_SPEC_RE.fullmatch(r)) for r in reqs):
                    raise SelfUpdateError("cannot self-update: uv tool install uses a custom package source; upgrade manually")
                custom = [k for k, v in tool.items() if (k not in _UV_ALLOWED_KEYS and v) or (k == "options" and v not in (None, {}))]
                if custom:
                    raise SelfUpdateError(f"cannot self-update: uv-receipt.toml contains custom tool settings ({', '.join(sorted(custom))}); upgrade manually with `uv tool install --reinstall --refresh-package {PACKAGE_NAME} {spec} ...`")
            else:
                main_pkg = tool.get("main_package") if isinstance(tool.get("main_package"), dict) else {}
                if tool.get("injected_packages"):
                    raise SelfUpdateError("cannot self-update: pipx environment has injected packages that `pipx install --force` would drop; upgrade manually with pipx")
                if main_pkg.get("pinned") is True or tool.get("pinned") is True:
                    raise SelfUpdateError("cannot self-update: pipx package is pinned; unpin or upgrade manually with pipx")
                raw_pip_args = _nonempty_pipx_args(main_pkg.get("pip_args"))
                preserved_pip_args = sorted({arg for arg in raw_pip_args if arg in _PIPX_PRESERVED_PIP_ARGS})
                custom_pip_args = [arg for arg in raw_pip_args if arg not in _PIPX_PRESERVED_PIP_ARGS]
                custom_venv_args = [arg for arg in _nonempty_pipx_args(tool.get("venv_args")) if arg not in _PIPX_BENIGN_VENV_ARGS]
                if (raw_backend := tool.get("backend")) is not None:
                    if not isinstance(raw_backend, str) or raw_backend not in {"pip", "uv"}:
                        raise SelfUpdateError("cannot self-update: pipx environment uses unsupported backend; upgrade manually with pipx")
                    pipx_backend = raw_backend
                if custom_pip_args or main_pkg.get("include_dependencies") or custom_venv_args:
                    raise SelfUpdateError("cannot self-update: pipx environment has custom install settings (--pip-args / --include-deps / --venv-args) that `pipx install --force` would drop; upgrade manually with pipx")
                pkg_or_url = main_pkg.get("package_or_url")
                if pkg_or_url is not None and not isinstance(pkg_or_url, str):
                    raise SelfUpdateError("cannot self-update: pipx install metadata has invalid package_or_url; upgrade manually with pipx")
                if isinstance(pkg_or_url, str) and pkg_or_url.strip():
                    m_plain = _PIPX_PLAIN_SPEC_RE.fullmatch(pkg_or_url)
                    pinned_ver = m_plain.group(2) if m_plain else None
                    ver_valid = True
                    if pinned_ver is not None:
                        try:
                            validate_version(pinned_ver)
                        except ValueError:
                            ver_valid = False
                    if not m_plain or not ver_valid or _norm_pkg(m_plain.group(1)) != PACKAGE_NAME or any(t in pkg_or_url.lower() for t in ("://", "/", "\\", "@", ".whl", ".tar.gz", ".zip")):
                        raise SelfUpdateError("cannot self-update: pipx install uses a custom URL, wheel, or version constraint specification; upgrade manually with pipx")
        if info.method == "uv":
            return ["uv", "tool", "install", "--python", _tool_python(info, which=resolve), "--reinstall", "--refresh-package", PACKAGE_NAME, spec]
        suffix = _detect_pipx_suffix(info)
        pip_args = sorted({"--no-cache-dir", *preserved_pip_args})
        return ["pipx", "install", *(["--global"] if _detect_pipx_is_global(info, run=runner, env=env_map) else []), *(["--backend", pipx_backend] if pipx_backend else []), "--force", "--python", _tool_python(info, which=resolve), *([f"--suffix={suffix}"] if suffix else []), f"--pip-args={' '.join(pip_args)}", spec]
    if info.method == "pip":
        is_user = os.path.abspath(info.executable) == os.path.abspath(sys.executable) and _path_under(Path(__file__), site.getusersitepackages())
        return [info.executable, "-m", "pip", "install", *(["--user"] if is_user else []), "--upgrade", spec]
    raise SelfUpdateError(f"cannot self-update ({info.reason}). {manual_update_guidance(info)}")


def _match_installable_release(releases: Mapping[str, Any], wanted: str) -> str:
    wanted_v = _parse_version(wanted)
    for rel_key, files in releases.items():
        try:
            if not isinstance(rel_key, str) or _parse_version(rel_key) != wanted_v:
                continue
            if not (isinstance(files, list) and any(isinstance(f, dict) and not f.get("yanked", False) and bool(f.get("url")) for f in files)):
                raise SelfUpdateError(f"version {wanted} has no downloadable non-yanked files on PyPI")
            return validate_version(rel_key)
        except ValueError:
            continue
    raise SelfUpdateError(f"version {wanted} not found on PyPI")


def fetch_pypi_version(target_version: str | None = None, *, timeout: float = DEFAULT_HTTP_TIMEOUT, opener: Callable[..., Any] | None = None) -> str:
    """Query the PyPI JSON API with safe TLS and a bounded timeout."""
    validated = validate_version(target_version) if target_version is not None else None
    req = urllib.request.Request(PYPI_JSON_URL, headers={"Accept": "application/json", "User-Agent": f"{PACKAGE_NAME}/{__version__}"})
    try:
        with (urllib.request.urlopen if opener is None else opener)(req, timeout=timeout, context=ssl.create_default_context()) as resp:
            payload = json.loads(resp.read(MAX_PYPI_BYTES).decode("utf-8"))
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ssl.SSLError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SelfUpdateError(f"failed to query PyPI ({PYPI_JSON_URL}): {exc}") from exc
    releases = payload.get("releases") if isinstance(payload, dict) else None
    if not isinstance(releases, dict) or not releases:
        raise SelfUpdateError("PyPI release metadata unavailable")
    if validated is not None:
        return _match_installable_release(releases, validated)
    latest = payload.get("info", {}).get("version") if isinstance(payload.get("info"), dict) else None
    try:
        return _match_installable_release(releases, validate_version(latest))
    except ValueError as exc:
        raise SelfUpdateError(f"PyPI returned invalid version: {latest!r}") from exc


def _installed_cli_argv(info: InstallInfo, *extra_args: str) -> list[str] | None:
    if info.method == "pip":
        return [info.executable, "-P", "-m", "code_mower.cli", *extra_args]
    exe_dir, ext, suffix = Path(info.executable).parent, (".exe" if os.name == "nt" else ""), (_detect_pipx_suffix(info) or "")
    binary = next((cand for name in ((f"code-mower{suffix}{ext}", f"code-mower{ext}") if suffix else (f"code-mower{ext}",)) if (cand := exe_dir / name).is_file()), None)
    return [str(binary), *extra_args] if binary is not None else None


def _verify_installed_version(
    info: InstallInfo, *, run: Callable[..., subprocess.CompletedProcess[str]], env: Mapping[str, str] | None = None
) -> str | None:
    if (argv := _installed_cli_argv(info, "--version")) is None:
        return None
    probe_env = {k: v for k, v in (os.environ if env is None else env).items() if k != "PYTHONPATH"}
    try:
        proc = run(argv, shell=False, capture_output=True, text=True, check=False, timeout=VERIFY_TIMEOUT, env=probe_env)
        match = VERSION_TOKEN_RE.search(proc.stdout or "") if proc.returncode == 0 else None
        return validate_version(match.group(1)) if match else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _validate_remote_path(flag: str, raw: str | Path | None) -> str | None:
    if raw is not None and (not (val := str(raw)) or val != val.strip() or val.startswith("-") or any(c in val for c in ("\x00", "\r", "\n"))):
        raise SelfUpdateError(f"invalid {flag}: {raw!r}")
    return None if raw is None else str(raw)
def _resolve_remote_runners_target(*, runners_host: str | None, runners_user: str | None, runners_root: str | Path | None, runners_venv_path: str | Path | None) -> tuple[str | None, str | None, str | None]:
    if runners_host is None:
        if any(v is not None for v in (runners_user, runners_root, runners_venv_path)):
            raise SelfUpdateError("--runners-user, --runners-root, and --runners-venv-path require --runners-host")
        return None, None, None
    from . import runners as _runners
    try:
        effective_host = _runners.validate_host(runners_host)
        if runners_user is not None:
            if "@" in effective_host or not isinstance(runners_user, str) or not runners_user or "@" in runners_user:
                raise SelfUpdateError("--runners-user cannot be combined with a user@host value in --runners-host" if "@" in effective_host else f"invalid --runners-user: {runners_user!r}")
            effective_host = _runners.validate_host(f"{runners_user}@{effective_host}")
    except _runners.RunnerError as exc:
        raise SelfUpdateError(str(exc)) from exc
    return effective_host, _validate_remote_path("--runners-root", runners_root), _validate_remote_path("--runners-venv-path", runners_venv_path)
def _maybe_runner_venv(*, target: str, check: bool, dry_run: bool = False, skip_runner_venv: bool, allow_downgrade: bool, run: Callable[..., subprocess.CompletedProcess[str]], env: Mapping[str, str] | None, home: Path | None, cli_version: str | None = None, drain_check: Callable[[], None] | None = None) -> dict[str, Any] | None:
    if skip_runner_venv:
        return {"status": "skipped", "reason": "--skip-runner-venv"}
    from . import runners as _runners
    try:
        if (venv_path := _runners.detect_local_runner_venv(env=env, home=home)) is None:
            return None
        if not allow_downgrade and cli_version is not None and _parse_version(cli_version) > _parse_version(target):
            chk = _runners.check_runner_venv_update(venv_path, target=cli_version, allow_downgrade=False, run=run, env=env, home=home)
            if chk.get("ok") is False:
                return chk
            return ({**chk, "target_version": target} if check else {"schema_version": _runners.SCHEMA_VERSION, "action": "upgrade", "host": "local", "venv_path": str(venv_path), "target": target, "dry_run": dry_run, "before_version": chk["current_version"], "after_version": chk["current_version"], "command": None, "affected_runners": [], "ok": True, "status": "up_to_date"}) if not chk["update_available"] else {"ok": False, "status": "version_mismatch", "venv_path": str(venv_path), "current_version": chk["current_version"], "target_version": cli_version, "pypi_version": target, "update_available": True, "error": f"installed CLI ({cli_version}) is ahead of PyPI latest ({target}) while runner venv ({venv_path}) is at {chk['current_version'] or 'missing'}; PyPI cannot synchronize runner venv to {cli_version} — install {cli_version} from your wheel/source checkout, pass `--version {target}`, or pass --skip-runner-venv"}
        return _runners.check_runner_venv_update(venv_path, target=target, allow_downgrade=allow_downgrade, run=run, env=env, home=home) if check else _runners.upgrade_runner_venv(venv_path=venv_path, target=target, dry_run=dry_run, run=run, env=env, home=home, include_runners=False, allow_downgrade=allow_downgrade, **({"before_mutate": drain_check} if (not dry_run and drain_check is not None) else {}))
    except (_runners.RunnerError, SelfUpdateError) as exc:
        return {"ok": False, "status": "error", "error": str(exc)}


def _resolve_sync_home(home: Path | None, env: Mapping[str, str] | None) -> Path | None:
    if home is not None or (raw := str((eff := os.environ if env is None else env).get("HOME") or eff.get("USERPROFILE") or "").strip()):
        return home if home is not None else Path(raw)
    with suppress(RuntimeError, OSError):
        return Path.home()
    return None
def _summarize_sync_rules_payload(payload: Mapping[str, Any], *, rc: int, check: bool, dry_run: bool, exit_drift: int = 1) -> dict[str, Any]:
    results = [r for r in (payload.get("results") or ()) if isinstance(r, Mapping)]
    hosted_changed, changed, up_to_date, skipped, drifted = sum(1 for r in results if r.get("kind") == "hosted" and r.get("changed")), sum(1 for r in results if r.get("changed")), sum(1 for r in results if r.get("kind") == "local" and r.get("status") == "up_to_date"), sum(1 for r in results if r.get("status") in {"skipped", "blocked_audit_runner"}), int(payload.get("drifted_count") or 0)
    bad = rc != 0 and not (check and rc == exit_drift)
    needs = (rc == exit_drift or drifted > 0 or hosted_changed > 0) if check else (changed > 0 if dry_run else False)
    ok, status, error = (False, "error", str(payload.get("message") or payload.get("error") or f"agent rule sync failed (exit code {rc})")) if bad else (True, ("drifted" if needs else "up_to_date") if check else ("dry_run" if dry_run else ("updated" if changed > 0 else "up_to_date")), None)
    return {"schema_version": payload.get("schema"), "ok": ok, "status": status, "dry_run": dry_run, "check": check, "drifted_count": drifted, "hosted_changed_count": hosted_changed, "changed_count": changed, "up_to_date_count": up_to_date, "skipped_count": skipped, "audit_runner_detected": bool(payload.get("audit_runner_detected")), "results": results, **({"update_available": False if bad else needs} if (check or dry_run) else {}), **({"error": error} if error is not None else {})}
def _cli_venv_root(info: InstallInfo) -> Path | None:
    return (root if (root := Path(info.executable).parent.parent).parent.is_dir() else None) if info.method in {"uv", "pipx"} else (next((p for p in (Path(info.executable).parent, Path(info.executable).parent.parent) if (p / "pyvenv.cfg").is_file()), None) if info.method == "pip" else None)


def _run_sync_rules_stage(*, check: bool, dry_run: bool, env: Mapping[str, str] | None, home: Path | None, post_install_info: InstallInfo | None = None, verify_info: InstallInfo | None = None, run: Callable[..., subprocess.CompletedProcess[str]] | None = None, _pending_out: dict[str, str] | None = None, _lock_stack: ExitStack | None = None, preview_from_version: str | None = None, target_version: str | None = None, before_mutate: Callable[[], None] | None = None) -> dict[str, Any]:
    sync_home = _resolve_sync_home(home, env)
    global_cwd, err_rep = (sync_home if (sync_home is not None and sync_home.is_absolute()) else None), (lambda msg, code=None: {"ok": False, "status": "error", "dry_run": dry_run, "check": check, **({"error_code": code} if code else {}), "error": msg})  # noqa: E731
    from . import agent_sync_rules as _agent_sync_rules
    if post_install_info is not None and not check and not dry_run:
        code = "import sys, code_mower, code_mower.agent_setup as _a, code_mower.agent_sync_rules as _s, code_mower.self_update as _u; from importlib import metadata as _m; exp, cur = sys.argv[1], getattr(code_mower, '__version__', ''); dist = _m.version('code-mower') if exp else ''; pv = getattr(_u, '_parse_version', lambda v: v); sys.exit(f'installed CLI version changed before --sync-rules (expected {exp}, got {cur or \"unknown\"}/{dist})') if (exp and not (pv(cur) == pv(exp) == pv(dist))) else sys.exit(_a.main(sys.argv[3:]))"
        argv = [post_install_info.executable, "-P", "-c", code, target_version or "", "agent", "sync-rules", "--json"] if post_install_info.method in {"pip", "uv", "pipx"} else _installed_cli_argv(post_install_info, "agent", "sync-rules", "--json")
        if argv is None:
            return err_rep("updated code-mower executable not found for --sync-rules")
        probe_env, runner_fn = {k: v for k, v in (os.environ if env is None else env).items() if k != "PYTHONPATH"}, (subprocess.run if run is None else run)
        probe_env.update({"HOME": str(home), **({"USERPROFILE": str(home)} if os.name == "nt" else {})}) if home is not None else None
        with ExitStack() as tmp_stack:
            try:
                tmp_stack.enter_context(_install_lock_cm(post_install_info, run=runner_fn, env=probe_env, home=home, timeout_seconds=30.0)[0])
                if _pending_out is not None:
                    tmp_cfg, real_sp = str(Path(tmp_stack.enter_context(tempfile.TemporaryDirectory(prefix="cm-sync-state-"))).resolve()), _agent_sync_rules.resolve_state_path(env=probe_env, home=home)
                    _lock_stack.enter_context(_agent_sync_rules._sync_lock(real_sp.parent / _agent_sync_rules.LOCK_FILENAME)) if _lock_stack is not None else None
                    _agent_sync_rules._write_state_json(Path(tmp_cfg) / _agent_sync_rules.STATE_FILENAME, existing_hashes) if (existing_hashes := _agent_sync_rules._read_hosted_state(real_sp, lock=_lock_stack is None)) else None
                    probe_env["CODE_MOWER_CONFIG_DIR"] = tmp_cfg
                if before_mutate is not None:
                    before_mutate()
                proc = runner_fn(argv, shell=False, capture_output=True, text=True, check=False, timeout=30.0, env=probe_env, **({"cwd": str(global_cwd)} if global_cwd is not None else {}))
            except (_agent_sync_rules.AgentSyncError, SelfUpdateError) as exc:
                return err_rep(str(exc), getattr(exc, "code", None))
            except (file_locks.FileLockError, OSError, subprocess.SubprocessError) as exc:
                return err_rep(f"post-upgrade agent sync-rules failed: {exc}")
        parsed = None
        with suppress(json.JSONDecodeError):
            parsed = json.loads(proc.stdout or "")
        if isinstance(parsed, dict) and isinstance(parsed.get("results"), list):
            _pending_out.update({str(r["state_key"]): str(r["sha256"]) for r in parsed["results"] if isinstance(r, Mapping) and r.get("kind") == "hosted" and r.get("changed") and r.get("state_key") and r.get("sha256")}) if (proc.returncode == 0 and _pending_out is not None) else None
            return _summarize_sync_rules_payload(parsed, rc=proc.returncode, check=False, dry_run=False)
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return err_rep(str(parsed.get("message") or parsed.get("error")), parsed.get("error_code")) if (isinstance(parsed, dict) and (parsed.get("message") or parsed.get("error"))) else err_rep(detail[-1] if (proc.returncode != 0 and detail) else (f"exit code {proc.returncode}" if proc.returncode != 0 else "post-upgrade `agent sync-rules --json` returned invalid JSON"))
    with ExitStack() as sync_stack:
        if not check and not dry_run and verify_info is not None:
            try:
                sync_stack.enter_context(_install_lock_cm(verify_info, run=run, env=env, home=home, timeout_seconds=30.0)[0])
                if target_version and ((lv := _verify_installed_version(verify_info, run=run, env=env)) is None or _parse_version(lv) != _parse_version(target_version)):
                    return err_rep(f"installed CLI version changed before --sync-rules (expected {target_version}, got {lv or 'unknown'})")
            except (SelfUpdateError, file_locks.FileLockError, OSError) as exc:
                return err_rep(f"unable to lock CLI venv for --sync-rules: {exc}")
        try:
            if not check and not dry_run and before_mutate is not None:
                before_mutate()
            payload, rc = _agent_sync_rules.run_sync_rules(dry_run=dry_run, check=check, env=env, home=home, cwd=global_cwd, _pending_out=_pending_out, _lock_stack=_lock_stack, before_mutate=before_mutate)
        except (_agent_sync_rules.AgentSyncError, SelfUpdateError) as exc:
            return err_rep(getattr(exc, "message", str(exc)), getattr(exc, "code", None))
    stage = _summarize_sync_rules_payload(payload, rc=rc, check=check, dry_run=dry_run, exit_drift=_agent_sync_rules.EXIT_DRIFT)
    stage.update({"template_version": preview_from_version, "preview_note": f"preview uses currently installed CLI ({preview_from_version}) rule templates; target ({target_version}) rules apply after CLI upgrade"}) if ((check or dry_run) and preview_from_version and target_version) else None
    return stage


def _run_runners_host_stage(*, host: str, target: str, check: bool, dry_run: bool, allow_downgrade: bool, runners_root: str | None, runners_venv_path: str | None, run: Callable[..., subprocess.CompletedProcess[str]], env: Mapping[str, str] | None, home: Path | None, cli_version: str | None = None) -> dict[str, Any]:
    from . import runners as _runners
    cli_ahead = not allow_downgrade and cli_version is not None and _parse_version(cli_version) > _parse_version(target)
    eff_target = cli_version if (cli_ahead and cli_version is not None) else target
    try:
        res = _runners.upgrade_runner_venv(host=host, target=eff_target, dry_run=(dry_run or check or cli_ahead), runners_dir=runners_root, venv_path=runners_venv_path, run=run, env=env, home=home, allow_downgrade=allow_downgrade)
    except _runners.RunnerError as exc:
        return {"ok": False, "status": "error", "host": host, "target": target, "dry_run": dry_run, "error": f"remote host {host} CLI does not support --no-downgrade; upgrade the remote CLI first or pass --version {target} to pin explicitly" if (not allow_downgrade and "unrecognized arguments" in str(exc) and "--no-downgrade" in str(exc)) else str(exc)}
    if res.get("ok") is not True:
        return {**res, "ok": False, "host": res.get("host") or host, "target": res.get("target") or target, "status": res.get("status") or "error", "error": str(res.get("error") or f"remote runner upgrade failed on {host}")}
    if "update_available" in res or not (isinstance(bv := res.get("before_version"), str) and bv):
        remote_avail = bool(res["update_available"]) if "update_available" in res else bool(res.get("commands"))
    else:
        tgt_v, remote_avail = _parse_version(eff_target), True
        with suppress(ValueError):
            remote_avail = (_parse_version(bv) != tgt_v) if allow_downgrade else (_parse_version(bv) < tgt_v)
        if not remote_avail and allow_downgrade and (check or dry_run or cli_ahead):
            try:
                st = _runners.run_runners_status(host=host, runners_dir=runners_root, venv_path=runners_venv_path, run=run, env=env, home=home)
            except _runners.RunnerError as exc:
                return {"ok": False, "status": "error", "host": host, "target": target, "dry_run": dry_run, "error": str(exc)}
            if st.get("ok") is not True:
                return {"ok": False, "status": str(st.get("status") or "error"), "host": st.get("host") or host, "target": target, "dry_run": dry_run, "error": str(st.get("error") or f"remote runner status failed on {host}")}
            r_list = [r for r in (st.get("runners") or ()) if isinstance(r, Mapping) and r.get("code_mower_runner", True) and not r.get("uses_different_venv")]
            vers = (st.get("venv_version"), *(r["venv_version"] for r in r_list if "venv_version" in r))
            try:
                if any(r.get("invalid_code_mower_python") or r.get("env_read_error") or ("venv_version" not in r and (r.get("venv_path") or r.get("venv_paths") or r.get("python_path"))) for r in r_list) or any(not isinstance(v, str) or not v for v in vers):
                    raise ValueError(f"remote runner status on {host} was inconclusive; unable to verify pinned version {eff_target}")
                remote_avail = any(pv != tgt_v for pv in [_parse_version(v) for v in vers])
            except ValueError as exc:
                return {**res, "ok": False, "status": "probe_failed", "host": st.get("host") or host, "target": target, "dry_run": dry_run, "command": None, "commands": [], "error": str(exc)}
    cleared = {"command": None, "commands": []} if not remote_avail else {}
    return ({**res, "ok": False, "status": "version_mismatch", "target": cli_version, "pypi_version": target, "dry_run": dry_run, "update_available": True, "error": f"installed CLI ({cli_version}) is ahead of PyPI latest ({target}) while remote runner host {host} is at {res.get('before_version') or 'missing'}; PyPI cannot synchronize remote runners to {cli_version} — pass `--version {target}` to pin explicitly"} if remote_avail else {**res, **cleared, "ok": True, "target": target, "dry_run": dry_run, "status": "dry_run" if dry_run else "up_to_date", "after_version": None if (dry_run or check) else res.get("before_version"), **({"check_only": True, "update_available": False} if check else ({"update_available": False} if dry_run else {}))}) if cli_ahead else ({**res, **cleared, "ok": True, "check_only": True, "update_available": remote_avail, "status": "update_available" if remote_avail else "up_to_date"} if check else ({**res, **cleared, "ok": True, "update_available": remote_avail} if dry_run else dict(res)))
def _build_steps(*, cli_ok: bool, cli_status: str, current_version: str, target_version: str, new_version: str | None, cli_error: str | None, runner_venv: Mapping[str, Any] | None, sync_rules: Mapping[str, Any] | None, runners_host: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    return [{"step": "cli", "ok": cli_ok, "status": cli_status, "current_version": current_version, "target_version": target_version, "new_version": new_version, **({"error": cli_error} if cli_error else {})}, *({"step": n, "ok": s.get("ok") is not False, "status": s.get("status", "unknown"), **{k: s[k] for k in ks if s.get(k) is not None}} for n, s, ks in (("runner_venv", runner_venv, ("venv_path", "reason", "error")), ("runners_host", runners_host, ("host", "before_version", "after_version", "target", "affected_runners", "reason", "error")), ("sync_rules", sync_rules, ("changed_count", "up_to_date_count", "drifted_count", "skipped_count", "reason", "error"))) if isinstance(s, Mapping))]
def _build_report(*, status: str, ok: bool, info: InstallInfo, current_version: str, target_version: str, new_version: str | None, check_only: bool, dry_run: bool = False, command: list[str] | None = None, command_env: dict[str, str] | None = None, update_available: bool | None = None, verified: bool | None = None, error: str | None = None, cwd: Path | None = None, runner_venv: dict[str, Any] | None = None, sync_rules: dict[str, Any] | None = None, runners_host: dict[str, Any] | None = None, steps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    summary: dict[str, Any] = {"old_version": current_version, "new_version": new_version, "installer": info.method, "repo_workflows_note": REPO_WORKFLOWS_NOTE, "agent_rules": AGENT_RULES_PATH, **({"runner_venv": runner_venv} if runner_venv is not None else {}), **{key: {k: val[k] for k in sk if k in val} for key, val, sk in (("sync_rules", sync_rules, ("ok", "status", "changed_count", "up_to_date_count", "drifted_count", "skipped_count", "reason", "error")), ("runners_host", runners_host, ("ok", "status", "host", "before_version", "after_version", "target", "affected_runners", "reason", "error"))) if val is not None}}
    return {"schema_version": SCHEMA_VERSION, "ok": ok, "status": status, "check_only": check_only, "dry_run": dry_run, "current_version": current_version, "target_version": target_version, "new_version": new_version, "installer": info.method, "installer_reason": info.reason, "command": command, "agent_rules_path": AGENT_RULES_PATH, "agent_rules_present": ((cwd or Path.cwd()) / AGENT_RULES_PATH).is_file(), "agent_update_summary": summary, **{k: v for k, v in (("command_env", command_env), ("update_available", update_available), ("verified", verified), ("error", error), ("steps", steps), ("runner_venv", runner_venv), ("sync_rules", sync_rules), ("runners_host", runners_host)) if v is not None}, **({"guidance": manual_update_guidance(info)} if info.method in {"editable", "unmanaged"} else {})}
def _finalize_chained_report(*, info: InstallInfo, current_version: str, target_version: str, new_version: str | None, check_only: bool, dry_run: bool, cli_status: str, cli_avail: bool | None, command: list[str] | None, cwd: Path | None, runner_venv: dict[str, Any] | None, sync_rules: dict[str, Any] | None, runners_host: dict[str, Any] | None, allow_downgrade: bool = False, command_env: dict[str, str] | None = None) -> dict[str, Any]:
    stages = (runner_venv, sync_rules, runners_host)
    failures = [(n, str(s.get("error") or fb)) for n, s, fb in (("runner_venv", runner_venv, "runner venv discovery failed" if check_only else "runner venv upgrade failed"), ("sync_rules", sync_rules, "agent rule sync failed"), ("runners_host", runners_host, "remote runner upgrade failed")) if isinstance(s, Mapping) and s.get("ok") is False]
    avail: bool | None = (bool(cli_avail) or any(isinstance(s, Mapping) and bool(s.get("update_available")) for s in stages)) if (check_only or dry_run) else None
    status, error = (((f"{failures[0][0]}_failed", failures[0][1]) if len(failures) == 1 else ("partial_failure", "; ".join(f"{n}: {m}" for n, m in failures))) if failures else (("unmanaged" if cli_status == "unmanaged" else ("update_available" if avail else "up_to_date")) if check_only else ("dry_run" if dry_run else ("updated" if (cli_status == "updated" or any(isinstance(s, Mapping) and s.get("status") == "updated" for s in stages)) else "up_to_date")), None))
    steps = _build_steps(cli_ok=True, cli_status=cli_status, current_version=current_version, target_version=target_version, new_version=new_version, cli_error=None, runner_venv=runner_venv, sync_rules=sync_rules, runners_host=runners_host)
    return _build_report(status=status, ok=not failures, info=info, current_version=current_version, target_version=target_version, new_version=new_version, check_only=check_only, dry_run=dry_run, command=command, command_env=command_env, update_available=avail, verified=(None if (check_only or dry_run) else (not (isinstance(runner_venv, Mapping) and runner_venv.get("ok") is False))), error=error, cwd=cwd, runner_venv=runner_venv, sync_rules=sync_rules, runners_host=runners_host, steps=steps)
def render_update_summary(report: Mapping[str, Any]) -> str:
    s = report["agent_update_summary"]
    rules = f"{AGENT_RULES_PATH} ({'present in repo' if report['agent_rules_present'] else 'see this file in Code Mower repos'})"
    lines = ["AGENT_UPDATE_SUMMARY", f"status: {report['status']}", f"version: {s['old_version']} -> {s['new_version'] or 'unknown'}", f"installer: {s['installer']}", f"repo_workflows: {s['repo_workflows_note']}", f"agent_rules: {rules}"]
    if report.get("dry_run"):
        lines.append("dry_run: true")
        if isinstance(cmd := report.get("command"), list) and cmd:
            env_prefix = (" ".join(f"{k}={shlex.quote(str(v))}" for k, v in sorted(ce.items())) + " ") if isinstance(ce := report.get("command_env"), Mapping) and ce else ""
            lines.append(f"planned_command: {env_prefix}{shlex.join(str(c) for c in cmd)}")
    if isinstance(rv := report.get("runner_venv"), Mapping):
        lines.append(f"runner_venv: skipped ({rv.get('reason', 'skipped')})" if rv.get("status") == "skipped" else f"runner_venv: {rv.get('before_version') or rv.get('current_version') or 'unknown'} -> {rv.get('after_version') or rv.get('target_version') or rv.get('target') or 'unknown'} ({rv.get('status', 'unknown')}) [{rv.get('venv_path', '')}]")
        lines.extend(f"  planned_runner_venv: {shlex.join(str(c) for c in cmd)}" for cmd in (rv.get("commands") or ()) if report.get("dry_run"))
    if isinstance(rh := report.get("runners_host"), Mapping):
        rh_host, st, suffix = rh.get("host", "unknown"), rh.get("status", "unknown"), (f" [runners: {', '.join(str(r) for r in rh['affected_runners'])}]" if rh.get("affected_runners") else "")
        lines.extend([f"runners_host: {rh_host} error ({rh.get('error', 'failed')})" if st == "error" else (f"runners_host: {rh_host} skipped ({rh.get('reason', 'skipped')})" if st == "skipped" else f"runners_host: {rh_host} {rh.get('before_version') or 'unknown'} -> {rh.get('after_version') or rh.get('target') or 'unknown'} ({st}){suffix}"), *(f"  planned_runners_host ({rh_host}): {shlex.join(str(c) for c in cmd)}" for cmd in (rh.get("commands") or ()) if report.get("dry_run"))])
    if isinstance(sr := report.get("sync_rules"), Mapping):
        st = sr.get("status", "unknown")
        lines.extend([f"sync_rules: error ({sr.get('error', 'failed')})" if st == "error" else (f"sync_rules: skipped ({sr.get('reason', 'skipped')})" if st == "skipped" else f"sync_rules: {st} (changed={sr.get('changed_count', 0)}, up_to_date={sr.get('up_to_date_count', 0)}, drifted={sr.get('drifted_count', 0)}, skipped={sr.get('skipped_count', 0)})"), *([f"  note: {sr['preview_note']}"] if sr.get("preview_note") else [])])
        for item in (sr.get("results") or ()) if st not in {"error", "skipped"} else ():
            lines.append(str(item["diff"]).rstrip("\n")) if (isinstance(item, Mapping) and report.get("dry_run") and item.get("kind") == "local" and item.get("diff")) else (lines.extend([f"--- Copy into {item.get('display_name', item.get('tool', 'hosted'))} ---", str(item["snippet"]).rstrip("\n"), "--- End snippet ---"]) if (isinstance(item, Mapping) and item.get("kind") == "hosted" and item.get("printed") and item.get("snippet")) else None)
    lines.extend(f"{k}: {report[k]}" for k in ("guidance", "error") if report.get(k))
    return "\n".join(lines) + "\n"
def _non_venv_lock_key(py_exe: str | Path, *, is_user: bool = False, run: Callable[..., subprocess.CompletedProcess[str]] | None = None, env: Mapping[str, str] | None = None, strict: bool = False) -> str:
    if is_user: return os.path.realpath(us) if (us := site.getusersitepackages()) else (_ for _ in ()).throw(SelfUpdateError("unable to resolve user site-packages for shared installation lock"))  # noqa: E701
    real_exe, is_self = os.path.realpath(str(py_exe)), (os.path.abspath(str(py_exe)) == os.path.abspath(sys.executable) and sys.prefix == sys.base_prefix)
    if is_self and (pl := sysconfig.get_path("purelib")) and (not strict or os.path.isdir(pl)): return os.path.realpath(pl)  # noqa: E701
    with suppress(OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        if not is_self and os.path.isfile(real_exe) and (p := (subprocess.run if run is None else run)([str(py_exe), "-P", "-c", "import os, sysconfig; print(os.path.realpath(sysconfig.get_path('purelib') or ''))"], shell=False, capture_output=True, text=True, check=False, timeout=15.0, env=env)).returncode == 0 and (out := (p.stdout or "").strip()) and os.path.isabs(out) and (not strict or os.path.isdir(out)): return os.path.realpath(out)  # noqa: E701
    return (_ for _ in ()).throw(SelfUpdateError(f"unable to resolve shared installation lock directory for {py_exe}")) if (strict and (is_self or os.path.isfile(real_exe))) else real_exe
@contextmanager
def _non_venv_lock_cm(lk_target: str, *, is_user: bool = False, lk_home: Path | None = None, user_fallback_key: str | None = None, timeout_seconds: float = INSTALLER_TIMEOUT) -> Any:
    from hashlib import sha256
    from . import runners as _runners
    with ExitStack() as stack:
        if not is_user and os.path.isdir(lk_target):
            if os.access(lk_target, os.W_OK) or user_fallback_key is None or lk_home is None:
                stack.enter_context(_runners._venv_upgrade_lock(Path(lk_target) / "code_mower", timeout_seconds=timeout_seconds))
            else:
                stack.enter_context(file_locks.exclusive_file_lock(lk_home / ".local/state/code-mower" / f"self-update-{sha256(user_fallback_key.encode('utf-8')).hexdigest()[:16]}.lock", timeout_seconds=timeout_seconds))
        elif lk_home is not None:
            stack.enter_context(file_locks.exclusive_file_lock(lk_home / ".local/state/code-mower" / f"self-update-{sha256(lk_target.encode('utf-8')).hexdigest()[:16]}.lock", timeout_seconds=timeout_seconds))
        yield
def _install_lock_cm(info: InstallInfo, *, run: Callable[..., subprocess.CompletedProcess[str]] | None, env: Mapping[str, str] | None, home: Path | None, require_lock: bool = False, timeout_seconds: float = INSTALLER_TIMEOUT) -> tuple[Any, Path | None, str, Path | None]:
    from . import runners as _runners
    env_map = os.environ if env is None else env
    is_user_pip = info.method == "pip" and os.path.abspath(info.executable) == os.path.abspath(sys.executable) and _path_under(Path(__file__), site.getusersitepackages())
    if (lk_venv := None if is_user_pip else _cli_venv_root(info)) is not None:
        return _runners._venv_upgrade_lock(lk_venv, timeout_seconds=timeout_seconds), lk_venv, "", None
    lk_home, lk_target = _resolve_sync_home(home, env), (_non_venv_lock_key(info.executable, is_user=is_user_pip, run=run, env=env_map, strict=True) if info.method == "pip" else os.path.realpath(info.executable))
    fb_key = os.path.realpath(us) if (not is_user_pip and info.method == "pip" and os.path.abspath(info.executable) == os.path.abspath(sys.executable) and site.ENABLE_USER_SITE and (us := site.getusersitepackages())) else None
    if (is_user_pip or not os.path.isdir(lk_target) or (fb_key is not None and not os.access(lk_target, os.W_OK))) and lk_home is None and (require_lock or os.path.isfile(info.executable)):
        raise SelfUpdateError("unable to resolve lock directory for non-venv self-update")
    return _non_venv_lock_cm(lk_target, is_user=is_user_pip, lk_home=lk_home, user_fallback_key=fb_key, timeout_seconds=timeout_seconds), None, lk_target, lk_home
def run_self_update(
    *, version: str | None = None, check: bool = False, dry_run: bool = False, no_downgrade: bool = False, skip_runner_venv: bool = False, require_drain_owner: str | None = None, control_plane_url: str | None = None, drain_token: str | None = None, check_gate_version: bool = False, check_local_worker: bool = False,
    sync_rules: bool = False, runners_host: str | None = None, runners_user: str | None = None,
    runners_root: str | Path | None = None, runners_venv_path: str | Path | None = None,
    current_version: str | None = None, install_info: InstallInfo | None = None,
    opener: Callable[..., Any] | None = None, run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None, cwd: Path | None = None,
    env: Mapping[str, str] | None = None, home: Path | None = None,
    _sync_pending_out: dict[str, str] | None = None, _sync_lock_stack: ExitStack | None = None,
) -> dict[str, Any]:
    current_version, validated = (__version__ if current_version is None else current_version), (validate_version(version) if version is not None else None); allow_dg = validated is not None and not no_downgrade  # noqa: E702
    remote_host, remote_root, remote_venv = _resolve_remote_runners_target(runners_host=runners_host, runners_user=runners_user, runners_root=runners_root, runners_venv_path=runners_venv_path)
    info, runner, resolver, env_map = (install_info if install_info is not None else detect_installation()), (subprocess.run if run is None else run), (shutil.which if which is None else which), (os.environ if env is None else env)

    if remote_host is not None and (require_drain_owner is not None or check_gate_version or check_local_worker): raise SelfUpdateError("--runners-host cannot be combined with fleet drain/gate guards")  # noqa: E701
    if require_drain_owner is not None and (not isinstance(require_drain_owner, str) or not require_drain_owner.strip() or len(require_drain_owner) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in require_drain_owner)):
        raise SelfUpdateError("invalid --require-drain-owner value")
    def _check_drain(target_ver: str | None = None) -> None:
        if require_drain_owner is not None or check_gate_version or check_local_worker:
            from . import worker_service as _ws
            _ws._verify_self_update_drain(control_plane_url, drain_token, require_drain_owner, target_version=target_ver, check_gate_version=check_gate_version, env=env_map, run=runner, check_local_worker=check_local_worker, check_runner_venv=not skip_runner_venv)
    def _run_chained(target: str, *, allow_downgrade: bool, cli_version: str | None = None, post_install: bool = False, cli_changing: bool = False) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
        rv = _maybe_runner_venv(target=target, check=check, dry_run=dry_run, skip_runner_venv=skip_runner_venv, allow_downgrade=allow_downgrade, run=runner, env=env, home=home, cli_version=cli_version, drain_check=(lambda: _check_drain(target)) if (require_drain_owner is not None or check_gate_version or check_local_worker) else None)
        rh = _run_runners_host_stage(host=remote_host, target=target, check=check, dry_run=dry_run, allow_downgrade=allow_downgrade, runners_root=remote_root, runners_venv_path=remote_venv, run=runner, env=env, home=home, cli_version=cli_version) if remote_host is not None else None
        sr_guard = (lambda: _check_drain(cli_version or target)) if (not check and not dry_run and (require_drain_owner is not None or check_gate_version or check_local_worker)) else None
        sr = _run_sync_rules_stage(check=check, dry_run=dry_run, env=env, home=home, post_install_info=info if post_install else None, verify_info=None if post_install else info, run=runner, _pending_out=_sync_pending_out, _lock_stack=_sync_lock_stack, preview_from_version=current_version if cli_changing else None, target_version=target if (check or dry_run) else (cli_version or target), before_mutate=sr_guard) if sync_rules else None
        return rv, sr, rh

    def _ver_fail_report(target_v: str, new_v: str | None, msg: str, cmd: list[str] | None) -> dict[str, Any]:
        sr_skip, rh_skip = ({"ok": False, "status": "skipped", "reason": "cli_update_failed"} if sync_rules else None), ({"ok": False, "status": "skipped", "host": remote_host, "target": target_v, "reason": "cli_update_failed"} if remote_host is not None else None)
        return _build_report(status="verification_failed", ok=False, info=info, current_version=current_version, target_version=target_v, new_version=new_v, check_only=False, dry_run=False, command=cmd, verified=False, error=msg, cwd=cwd, sync_rules=sr_skip, runners_host=rh_skip, steps=_build_steps(cli_ok=False, cli_status="verification_failed", current_version=current_version, target_version=target_v, new_version=new_v, cli_error=msg, runner_venv=None, sync_rules=sr_skip, runners_host=rh_skip))
    if check:
        target = fetch_pypi_version(validated, opener=opener)
        cur_v, tgt_v = _parse_version(current_version), _parse_version(target)
        if validated is not None and no_downgrade and cur_v > tgt_v: raise SelfUpdateError(f"refusing downgrade from {current_version} to {target}; omit --no-downgrade to downgrade explicitly")  # noqa: E701
        cli_avail = (cur_v != tgt_v) if allow_dg else (tgt_v > cur_v)
        rv, sr, rh = _run_chained(target, allow_downgrade=allow_dg, cli_version=current_version, cli_changing=cli_avail)
        cli_status = "unmanaged" if info.method in {"editable", "unmanaged"} else ("update_available" if cli_avail else "up_to_date")
        return _finalize_chained_report(info=info, current_version=current_version, target_version=target, new_version=target if cli_avail else current_version, check_only=True, dry_run=dry_run, cli_status=cli_status, cli_avail=cli_avail, command=None, cwd=cwd, runner_venv=rv, sync_rules=sr, runners_host=rh)

    if info.method in {"editable", "unmanaged"}:
        raise SelfUpdateError(f"cannot self-update ({info.reason}). {manual_update_guidance(info)}")
    target = fetch_pypi_version(validated, opener=opener)
    if validated is not None and no_downgrade and _parse_version(current_version) > _parse_version(target): raise SelfUpdateError(f"refusing downgrade from {current_version} to {target}; omit --no-downgrade to downgrade explicitly")  # noqa: E701
    if (validated is None or (no_downgrade and dry_run)) and _parse_version(current_version) >= _parse_version(target):
        up_ver = current_version
        if not dry_run and sync_rules:
            try:
                with _install_lock_cm(info, run=runner, env=env_map, home=home, timeout_seconds=30.0)[0]:
                    lv = _verify_installed_version(info, run=runner, env=env_map)
            except (SelfUpdateError, file_locks.FileLockError, OSError) as exc:
                return _ver_fail_report(target, None, f"unable to lock CLI venv for --sync-rules: {exc}", None)
            if lv is None:
                return _ver_fail_report(target, None, f"unable to verify installed code-mower version before --sync-rules (expected {current_version})", None)
            up_ver = "" if _parse_version(lv) < _parse_version(target) else lv
        if up_ver:
            rv, sr, rh = _run_chained(target, allow_downgrade=False, cli_version=up_ver, post_install=_parse_version(up_ver) != _parse_version(current_version))
            return _finalize_chained_report(info=info, current_version=current_version, target_version=target, new_version=up_ver, check_only=False, dry_run=dry_run, cli_status="updated" if _parse_version(up_ver) != _parse_version(current_version) else "up_to_date", cli_avail=False, command=None, cwd=cwd, runner_venv=rv, sync_rules=sr, runners_host=rh)

    run_env: dict[str, str] | None = dict(env_map) if env is not None else None
    cmd_env: dict[str, str] | None = None

    def _plan_install() -> tuple[list[str], dict[str, str] | None, dict[str, str] | None]:
        planned_argv = build_update_command(info, target, which=resolver, run=runner, env=env_map)
        if info.method == "uv":
            uv_venv = Path(info.executable).parent.parent
            if not uv_venv.parent.is_dir():
                raise SelfUpdateError(f"uv tool directory not found: {uv_venv.parent}")
            c_env = {"UV_NO_CACHE": "1", "UV_TOOL_DIR": str(uv_venv.parent), "UV_TOOL_BIN_DIR": _uv_tool_bin_dir(uv_venv)}
            return planned_argv, c_env, {**env_map, **c_env}
        if info.method == "pipx":
            c_env = {"UV_NO_CACHE": "1"}
            return planned_argv, c_env, {**env_map, **c_env}
        return planned_argv, None, run_env

    if dry_run:
        argv, cmd_env, _ = _plan_install()
        rv, sr, rh = _run_chained(target, allow_downgrade=allow_dg, cli_changing=_parse_version(current_version) != _parse_version(target))
        return _finalize_chained_report(info=info, current_version=current_version, target_version=target, new_version=target, check_only=False, dry_run=True, cli_status="dry_run", cli_avail=True, command=argv, command_env=cmd_env, cwd=cwd, runner_venv=rv, sync_rules=sr, runners_host=rh, allow_downgrade=allow_dg)
    cli_venv, live_already, verified, argv = _cli_venv_root(info), None, None, []
    try:
        lk_cm, lk_venv, lk_target, lk_home = _install_lock_cm(info, run=runner, env=env_map, home=home, require_lock=bool(no_downgrade or require_drain_owner is not None or check_gate_version or check_local_worker), timeout_seconds=INSTALLER_TIMEOUT)
        with lk_cm:
            if ((lk_venv is not None and (lk_venv / "pyvenv.cfg").is_file()) or (lk_venv is None and (os.path.isdir(lk_target) or lk_home is not None)) or no_downgrade) and not allow_dg:
                if (lv := _verify_installed_version(info, run=runner, env=env_map)) is None:
                    raise SelfUpdateError(f"unable to verify installed code-mower version in {cli_venv or info.executable}; pass --version {target} to pin explicitly")
                if validated is not None and _parse_version(lv) > _parse_version(target): raise SelfUpdateError(f"refusing downgrade from {lv} to {target}; omit --no-downgrade to downgrade explicitly")  # noqa: E701
                if _parse_version(lv) >= _parse_version(target):
                    live_already = lv
            if live_already is None:
                argv, cmd_env, eff_run_env = _plan_install()
                _check_drain(target)
                proc = runner(argv, shell=False, capture_output=True, text=True, check=False, timeout=INSTALLER_TIMEOUT, env=eff_run_env)
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                    raise SelfUpdateError(f"installer failed ({' '.join(argv)}): {detail[-1] if detail else f'exit code {proc.returncode}'}")
                verified = _verify_installed_version(info, run=runner, env=env_map)
    except (OSError, subprocess.SubprocessError, file_locks.FileLockError) as exc:
        raise SelfUpdateError(f"failed to run {' '.join(argv) if argv else info.method}: {exc}") from exc
    if live_already is not None:
        rv, sr, rh = _run_chained(target, allow_downgrade=False, cli_version=live_already, post_install=True)
        return _finalize_chained_report(info=info, current_version=current_version, target_version=target, new_version=live_already, check_only=False, dry_run=False, cli_status="updated" if _parse_version(live_already) != _parse_version(current_version) else "up_to_date", cli_avail=False, command=None, cwd=cwd, runner_venv=rv, sync_rules=sr, runners_host=rh)
    if verified is None or _parse_version(verified) != _parse_version(target):
        msg = f"installer succeeded, but post-install version verification failed (expected {target})" if verified is None else f"installer succeeded, but post-install verification {'still reported old version ' if _parse_version(verified) == _parse_version(current_version) else 'reported '}{verified} instead of target {target}"
        return _ver_fail_report(target, verified, msg, argv)
    rv, sr, rh = _run_chained(target, allow_downgrade=allow_dg, post_install=True)
    return _finalize_chained_report(info=info, current_version=current_version, target_version=target, new_version=verified, check_only=False, dry_run=False, cli_status="updated" if _parse_version(verified) != _parse_version(current_version) else "up_to_date", cli_avail=None, command=argv, command_env=cmd_env, cwd=cwd, runner_venv=rv, sync_rules=sr, runners_host=rh, allow_downgrade=allow_dg)
def _emit_with_hosted_state(report: dict[str, Any], pending: dict[str, str], *, as_json: bool, out_stream: Any) -> int:
    from . import agent_sync_rules as _agent_sync_rules
    sp, emitted = _agent_sync_rules.resolve_state_path(), [False]
    if not as_json:
        emit_text = lambda: (emitted.__setitem__(0, True), print(render_update_summary(report), end="", flush=True, file=out_stream))  # noqa: E731
        try:
            _agent_sync_rules._persist_hosted_updates(sp, pending, before_commit=emit_text, _locked=True)
        except _agent_sync_rules.AgentSyncError as exc:
            return (emit_text() if not emitted[0] else None, print(f"error: {exc.message}", file=sys.stderr), 1)[2]
        return 0 if report["ok"] else 1
    existed, prev, persisted = False, {}, False
    try:
        (existed, prev), persisted = _agent_sync_rules._persist_hosted_updates(sp, pending, _locked=True), True
    except _agent_sync_rules.AgentSyncError as exc:
        sr_err = {**(report.get("sync_rules") or {}), "ok": False, "status": "error", "error_code": exc.code, "error": exc.message}
        report = {**report, "ok": False, "status": "sync_rules_failed" if report["ok"] else "partial_failure", "error": exc.message if report["ok"] else f"{report.get('error', '')}; sync_rules: {exc.message}", "sync_rules": sr_err, "steps": [({**st, "ok": False, "status": "error", "error": exc.message} if st.get("step") == "sync_rules" else st) for st in (report.get("steps") or ())], "agent_update_summary": {**report["agent_update_summary"], "sync_rules": {k: sr_err[k] for k in ("ok", "status", "changed_count", "up_to_date_count", "drifted_count", "skipped_count", "error") if k in sr_err}}}
    try:
        print(json.dumps(report, indent=2, sort_keys=True), flush=True, file=out_stream)
    except BaseException:
        with suppress(_agent_sync_rules.AgentSyncError):
            _agent_sync_rules._rollback_hosted_state(sp, existed, prev, pending, _locked=True) if persisted else None
        raise
    return 0 if report["ok"] else 1
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="code-mower self-update", description="Check for or install updates to the packaged code-mower CLI.")
    for flag, kw in (("--version", {"default": None, "help": "Install or check a specific PyPI version (e.g. 1.9.0)"}), ("--check", {"action": "store_true", "help": "Query PyPI and report update status without mutating"}), ("--dry-run", {"action": "store_true", "help": "Plan CLI, rule-sync, and remote runner updates without mutating"}), ("--no-downgrade", {"action": "store_true", "help": "Refuse downgrading below the installed version even when --version is specified"}), ("--skip-runner-venv", {"action": "store_true", "help": "Skip upgrading the local shared audit-runner-venv if present"}), ("--sync-rules", {"action": "store_true", "help": "Sync global AI client builder rules after updating the CLI"}), ("--runners-host", {"default": None, "help": "Upgrade self-hosted audit runners on an SSH host (host or user@host)"}), ("--runners-user", {"default": None, "help": "SSH username for --runners-host when host omits user@"}), ("--runners-root", {"default": None, "help": "Remote runners directory forwarded to `runners upgrade --runners-dir`"}), ("--runners-venv-path", {"default": None, "help": "Remote shared runner venv path forwarded to `runners upgrade --venv-path`"}), ("--require-drain-owner", {"default": None, "help": argparse.SUPPRESS}), ("--control-plane-url", {"default": None, "help": argparse.SUPPRESS}), ("--drain-token-stdin", {"action": "store_true", "help": argparse.SUPPRESS}), ("--check-gate-version", {"action": "store_true", "help": argparse.SUPPRESS}), ("--check-local-worker", {"action": "store_true", "help": argparse.SUPPRESS}), ("--json", {"action": "store_true", "help": "Emit structured JSON output"})):
        parser.add_argument(flag, **kw)
    args, pending_hosted = parser.parse_args(argv), {}
    with ExitStack() as sync_lock:
        try:
            from . import worker_service as _ws
            report = run_self_update(version=args.version, check=args.check, dry_run=args.dry_run, no_downgrade=bool(args.no_downgrade), skip_runner_venv=args.skip_runner_venv, sync_rules=args.sync_rules, runners_host=args.runners_host, runners_user=args.runners_user, runners_root=args.runners_root, runners_venv_path=args.runners_venv_path, require_drain_owner=args.require_drain_owner, control_plane_url=args.control_plane_url, drain_token=(_ws._read_drain_token() if args.drain_token_stdin else None), check_gate_version=bool(args.check_gate_version), check_local_worker=bool(args.check_local_worker), _sync_pending_out=pending_hosted, _sync_lock_stack=sync_lock)
        except (ValueError, SelfUpdateError) as exc:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "ok": False, "status": "error", "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
            return 1
        out_stream = sys.stdout if (args.json or report["ok"]) else sys.stderr
        if pending_hosted:
            return _emit_with_hosted_state(report, pending_hosted, as_json=args.json, out_stream=out_stream)
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_update_summary(report), end="\n" if args.json else "", file=out_stream)
    return 0 if report["ok"] else 1
