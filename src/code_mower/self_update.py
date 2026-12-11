"""Self-update helper for packaged Code Mower CLI installations (#1220)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from . import __version__
from .agent_rules import AGENT_RULES_PATH

PACKAGE_NAME = "code-mower"
PYPI_JSON_URL = "https://pypi.org/pypi/code-mower/json"
SCHEMA_VERSION = "code_mower.selfUpdate.v1"
DEFAULT_HTTP_TIMEOUT, INSTALLER_TIMEOUT, VERIFY_TIMEOUT, MAX_PYPI_BYTES = 10.0, 300.0, 15.0, 10 * 1024 * 1024
VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}(?:[a-zA-Z0-9._-]+)?\Z")
VERSION_TOKEN_RE = re.compile(r"code-mower\s+([0-9]+(?:\.[0-9]+){1,3}(?:[a-zA-Z0-9._-]+)?)")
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


def validate_version(raw: str) -> str:
    """Validate a PyPI version string against the strict allowlist and PEP 440."""
    if not isinstance(raw, str) or not raw or len(raw) > 64 or not VERSION_RE.fullmatch(raw):
        raise ValueError(f"invalid version specifier: {raw!r}")
    try:
        Version(raw)
    except InvalidVersion as exc:
        raise ValueError(f"invalid PEP 440 version: {raw!r}") from exc
    return raw


def _is_under(path: Path, base: str | None) -> bool:
    try:
        return bool(base) and Path(os.path.abspath(str(path))).is_relative_to(Path(os.path.abspath(base)))
    except (OSError, ValueError):
        return False


def _parse_direct_url(raw: str | None) -> tuple[str | None, bool]:
    if not isinstance(raw, str) or not raw.strip():
        return None, False
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None, False
    if not isinstance(parsed, dict):
        return None, False
    url = parsed.get("url") if isinstance(parsed.get("url"), str) else None
    return url, isinstance(parsed.get("dir_info"), dict) and parsed["dir_info"].get("editable") is True


def detect_installation(
    *, executable: str | Path | None = None, dist: metadata.Distribution | None = None, env: Mapping[str, str] | None = None
) -> InstallInfo:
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
    if ("uv", "tools") in pairs or _is_under(exe_path, env_map.get("UV_TOOL_DIR")) or (venv_root / "uv-receipt.toml").is_file():
        return InstallInfo("uv", exe_str, "detected uv tool environment", direct_url, installer)
    pipx_venvs = env_map.get("PIPX_LOCAL_VENVS") or (str(Path(env_map["PIPX_HOME"]) / "venvs") if env_map.get("PIPX_HOME") else None)
    if ("pipx", "venvs") in pairs or _is_under(exe_path, pipx_venvs) or (venv_root / "pipx_metadata.json").is_file():
        return InstallInfo("pipx", exe_str, "detected pipx environment", direct_url, installer)
    if installer == "pip":
        return InstallInfo("pip", exe_str, "detected pip installation (INSTALLER=pip)", direct_url, installer)
    reason = "installed via uv outside uv tool directory" if installer == "uv" else f"unsupported or unknown installer ({installer or 'none'})"
    return InstallInfo("unmanaged", exe_str, reason, direct_url, installer)


def manual_update_guidance(info: InstallInfo) -> str:
    if info.method == "editable":
        return "Editable checkout detected: run `git pull` and reinstall (e.g. `python -m pip install -e .`)."
    if info.installer_marker == "uv":
        return "Installed via uv outside `uv tool`: run `uv pip install --upgrade code-mower`."
    return "Unmanaged installation: upgrade using the package manager or checkout that installed `code-mower`."


def _tool_python(info: InstallInfo, *, which: Callable[[str], str | None]) -> str:
    exe_path = Path(info.executable)
    try:
        resolved = exe_path.resolve(strict=True)
        venv_root = exe_path.parent.parent.resolve(strict=True)
    except OSError:
        resolved = venv_root = None
    if resolved is not None and venv_root is not None and not resolved.is_relative_to(venv_root) and resolved.is_file():
        return str(resolved)
    ver = f"{sys.version_info.major}.{sys.version_info.minor}"
    return ver if info.method == "uv" else (which(f"python{ver}") or f"python{ver}")


def build_update_command(
    info: InstallInfo, version: str, *, which: Callable[[str], str | None] | None = None
) -> list[str]:
    """Return the exact version-pinned subprocess argv (`shell=False`) for the detected installer."""
    resolve = shutil.which if which is None else which
    spec = f"{PACKAGE_NAME}=={validate_version(version)}"
    if info.method == "uv":
        if not resolve("uv"):
            raise SelfUpdateError("`uv` executable not found on PATH")
        return ["uv", "tool", "install", "--python", _tool_python(info, which=resolve), "--reinstall", "--refresh-package", PACKAGE_NAME, spec]
    if info.method == "pipx":
        if not resolve("pipx"):
            raise SelfUpdateError("`pipx` executable not found on PATH")
        return ["pipx", "install", "--force", "--python", _tool_python(info, which=resolve), spec]
    if info.method == "pip":
        return [info.executable, "-m", "pip", "install", "--upgrade", spec]
    raise SelfUpdateError(f"cannot self-update ({info.reason}). {manual_update_guidance(info)}")


def fetch_pypi_version(
    target_version: str | None = None, *, timeout: float = DEFAULT_HTTP_TIMEOUT, opener: Callable[..., Any] | None = None
) -> str:
    """Query the PyPI JSON API with safe TLS and a bounded timeout."""
    open_url = urllib.request.urlopen if opener is None else opener
    validated = validate_version(target_version) if target_version is not None else None
    req = urllib.request.Request(PYPI_JSON_URL, headers={"Accept": "application/json", "User-Agent": f"{PACKAGE_NAME}/{__version__}"})
    try:
        with open_url(req, timeout=timeout, context=ssl.create_default_context()) as resp:
            payload = json.loads(resp.read(MAX_PYPI_BYTES).decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SelfUpdateError(f"failed to query PyPI ({PYPI_JSON_URL}): {exc}") from exc
    if not isinstance(payload, dict):
        raise SelfUpdateError("unexpected PyPI response payload")
    if validated is not None:
        releases = payload.get("releases")
        if isinstance(releases, dict) and releases:
            req_v = Version(validated)
            for rel_key in releases:
                if not isinstance(rel_key, str):
                    continue
                try:
                    if Version(rel_key) == req_v:
                        return validate_version(rel_key)
                except (InvalidVersion, ValueError):
                    continue
            raise SelfUpdateError(f"version {validated} not found on PyPI")
        return validated
    latest = payload.get("info", {}).get("version") if isinstance(payload.get("info"), dict) else None
    try:
        return validate_version(latest)
    except ValueError as exc:
        raise SelfUpdateError(f"PyPI returned invalid version: {latest!r}") from exc


def _verify_installed_version(
    info: InstallInfo, *, run: Callable[..., subprocess.CompletedProcess[str]], which: Callable[[str], str | None]
) -> str | None:
    sibling = Path(info.executable).parent / ("code-mower.exe" if os.name == "nt" else "code-mower")
    argv = [info.executable, "-m", "code_mower.cli", "--version"]
    if info.method != "pip":
        if sibling.is_file():
            argv = [str(sibling), "--version"]
        elif (resolved := which("code-mower")):
            argv = [resolved, "--version"]
    try:
        proc = run(argv, shell=False, capture_output=True, text=True, check=False, timeout=VERIFY_TIMEOUT)
        match = VERSION_TOKEN_RE.search(proc.stdout or "") if proc.returncode == 0 else None
        return validate_version(match.group(1)) if match else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _build_report(
    *, status: str, ok: bool, info: InstallInfo, current_version: str, target_version: str, new_version: str | None,
    check_only: bool, command: list[str] | None = None, update_available: bool | None = None,
    verified: bool | None = None, error: str | None = None, cwd: Path | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION, "ok": ok, "status": status, "check_only": check_only,
        "current_version": current_version, "target_version": target_version, "new_version": new_version,
        "installer": info.method, "installer_reason": info.reason, "command": command,
        "agent_rules_path": AGENT_RULES_PATH, "agent_rules_present": ((cwd or Path.cwd()) / AGENT_RULES_PATH).is_file(),
        "agent_update_summary": {
            "old_version": current_version, "new_version": new_version, "installer": info.method,
            "repo_workflows_note": REPO_WORKFLOWS_NOTE, "agent_rules": AGENT_RULES_PATH,
        },
    }
    for key, val in (("update_available", update_available), ("verified", verified), ("error", error)):
        if val is not None:
            report[key] = val
    if info.method in {"editable", "unmanaged"}:
        report["guidance"] = manual_update_guidance(info)
    return report


def render_update_summary(report: Mapping[str, Any]) -> str:
    s = report["agent_update_summary"]
    rules = f"{AGENT_RULES_PATH} ({'present in repo' if report['agent_rules_present'] else 'see this file in Code Mower repos'})"
    lines = [
        "AGENT_UPDATE_SUMMARY", f"status: {report['status']}",
        f"version: {s['old_version']} -> {s['new_version'] or 'unknown'}",
        f"installer: {s['installer']}", f"repo_workflows: {s['repo_workflows_note']}", f"agent_rules: {rules}",
    ]
    for key in ("guidance", "error"):
        if report.get(key):
            lines.append(f"{key}: {report[key]}")
    return "\n".join(lines) + "\n"


def run_self_update(
    *, version: str | None = None, check: bool = False, current_version: str = __version__,
    install_info: InstallInfo | None = None, opener: Callable[..., Any] | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None, cwd: Path | None = None,
) -> dict[str, Any]:
    validated = validate_version(version) if version is not None else None
    info = install_info if install_info is not None else detect_installation()
    if check:
        target = fetch_pypi_version(validated, opener=opener)
        cur_v, tgt_v = Version(current_version), Version(target)
        avail = (cur_v != tgt_v) if validated is not None else (tgt_v > cur_v)
        status = "unmanaged" if info.method in {"editable", "unmanaged"} else ("update_available" if avail else "up_to_date")
        new_ver = target if avail else current_version
        return _build_report(status=status, ok=True, info=info, current_version=current_version, target_version=target, new_version=new_ver, check_only=True, update_available=avail, cwd=cwd)

    if info.method in {"editable", "unmanaged"}:
        raise SelfUpdateError(f"cannot self-update ({info.reason}). {manual_update_guidance(info)}")
    if validated is None:
        target = fetch_pypi_version(None, opener=opener)
        if Version(current_version) >= Version(target):
            return _build_report(status="up_to_date", ok=True, info=info, current_version=current_version, target_version=target, new_version=current_version, check_only=False, verified=True, cwd=cwd)
    else:
        target = validated

    runner, resolver = (subprocess.run if run is None else run), (shutil.which if which is None else which)
    argv = build_update_command(info, target, which=resolver)
    try:
        proc = runner(argv, shell=False, capture_output=True, text=True, check=False, timeout=INSTALLER_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SelfUpdateError(f"failed to run {' '.join(argv)}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise SelfUpdateError(f"installer failed ({' '.join(argv)}): {detail[-1] if detail else f'exit code {proc.returncode}'}")

    verified_version = _verify_installed_version(info, run=runner, which=resolver)
    if verified_version is None or Version(verified_version) != Version(target):
        if verified_version is None:
            msg = f"installer succeeded, but post-install version verification failed (expected {target})"
        elif Version(verified_version) == Version(current_version):
            msg = f"installer succeeded, but post-install verification still reported old version {verified_version} instead of target {target}"
        else:
            msg = f"installer succeeded, but post-install verification reported {verified_version} instead of target {target}"
        return _build_report(status="verification_failed", ok=False, info=info, current_version=current_version, target_version=target, new_version=verified_version, check_only=False, command=argv, verified=False, error=msg, cwd=cwd)

    status = "updated" if Version(verified_version) != Version(current_version) else "up_to_date"
    return _build_report(status=status, ok=True, info=info, current_version=current_version, target_version=target, new_version=verified_version, check_only=False, command=argv, verified=True, cwd=cwd)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="code-mower self-update", description="Check for or install updates to the packaged code-mower CLI.")
    parser.add_argument("--version", default=None, help="Install or check a specific PyPI version (e.g. 1.9.0)")
    parser.add_argument("--check", action="store_true", help="Query PyPI and report update status without mutating")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output")
    args = parser.parse_args(argv)
    try:
        report = run_self_update(version=args.version, check=args.check)
    except (ValueError, SelfUpdateError) as exc:
        if args.json:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "ok": False, "status": "error", "error": str(exc)}, indent=2, sort_keys=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_update_summary(report), end="", file=sys.stdout if report["ok"] else sys.stderr)
    return 0 if report["ok"] else 1
