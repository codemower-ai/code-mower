"""Self-hosted runner inventory, shared venv upgrades, and onboarding (#1223)."""

from __future__ import annotations

import argparse
import errno
import getpass
import json
import math
import os
import platform
import plistlib
import re
import secrets
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import xml.parsers.expat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

try:
    import pwd
except ImportError:  # pragma: no cover - non-POSIX fallback.
    pwd = None  # type: ignore[assignment]

from . import __version__, file_locks
from .audit_progress import redact_detail
from .audit_publication import SECRET_OR_DENYLIST_PATTERNS
from .claude_cli_environment import isolated_claude_cli_env
from .doctor_checks.common import STATUS_PASS
from .doctor_checks.provider_probe_evaluation import evaluate_json_probe
from .provider_runners.process import cleanup_ephemeral_audit_home, prepare_ephemeral_audit_home
from .self_update import PACKAGE_NAME, VERSION_TOKEN_RE, _parse_version, validate_version

SCHEMA_VERSION, DEFAULT_RUNNERS_DIR = "code_mower.runners.v1", "code-mower-audit-runners"
DEFAULT_SHARED_ENV_REL = Path(".config/code-mower/runner-shared.env")
CLAUDE_OAUTH_EXPIRES_AT_KEY = "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT"
MAX_ENV_FILE_BYTES = 262144
_STRICT_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*\Z")
_EXPIRES_AT_RE = re.compile(
    r"^(?:[0-9]{1,20}|[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,9})?)?(?:Z|[+-][0-9]{2}:?[0-9]{2})?)?)\Z"
)
_UNICODE_LINE_SEPS = frozenset("\x85\u2028\u2029")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-_]")
_REMOTE_REDACTED_MSG = "remote sync-env error (details redacted; inspect remote host)"
_REMOTE_SECRET_TRIGGER_RE = re.compile(r"(?:[=:@]|\b(?:bearer|basic|token|authorization|password|passwd|secret|api[_-]?key|cookie|credential)\b|[A-Za-z0-9_+/-]{24,})", re.IGNORECASE)
DEFAULT_VENV_REL, LEGACY_VENV_REL = Path(".local/share/code-mower/audit-runner-venv"), Path(".local/share/code-mower/audit-venv")
DEFAULT_ENABLED_VAR = "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED"
RUNNER_VENV_ENV_KEY, RUNNER_PYTHON_ENV_KEY = "CODE_MOWER_RUNNER_VENV", "CODE_MOWER_PYTHON"
SYSTEM_SYSTEMD_DIR = Path("/etc/systemd/system")
SSH_TIMEOUT, UPGRADE_TIMEOUT, VERIFY_TIMEOUT, GH_TIMEOUT = 30.0, 300.0, 15.0, 30.0
MAX_LOCAL_STATUS_SECONDS, MAX_LOCAL_UPGRADE_SECONDS = 90.0, 600.0
REMOTE_STATUS_SSH_TIMEOUT = MAX_LOCAL_STATUS_SECONDS + SSH_TIMEOUT + 30.0
REMOTE_UPGRADE_SSH_TIMEOUT = MAX_LOCAL_UPGRADE_SECONDS + SSH_TIMEOUT + 60.0
SMOKE_PROVIDERS = ("claude", "codex")
DEFAULT_SMOKE_TIMEOUT, MAX_SMOKE_TIMEOUT = 60.0, 120.0
_CLAUDE_SMOKE_ARGV = (
    "claude", "--print", "--output-format", "json", "--no-session-persistence",
    "--setting-sources", "local", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
    "--disable-slash-commands", "--tools", "", "--model", "sonnet", "--max-budget-usd", "0.05",
    "Reply with exactly: ok",
)
_CODEX_SMOKE_ARGV = (
    "codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check",
    "-c", "project_doc_max_bytes=0", "Reply with exactly: ok",
)
_CLAUDE_SMOKE_PROBE_CFG: Mapping[str, Any] = {
    "doctor_probe_expect_json": True,
    "doctor_probe_expect_json_field": "result",
    "doctor_probe_expect_json_value": "ok",
    "doctor_probe_error_fields": ("is_error", "api_error_status"),
    "doctor_probe_auth_status_fields": ("api_error_status",),
}
_AUTH_ERROR_RE = re.compile(
    r"(?:(?:status|http|error|code)[:=\s]*(?:401|403)\b|\b(?:401|403)\s+(?:unauthorized|forbidden)\b|"
    r"unauthorized|forbidden|unauthenticated|not authenticated|not logged in|logged out|"
    r"invalid authentication|authentication failed|authentication credentials|"
    r"invalid api key|missing api key|auth token|oauth|keychain|"
    r"token expired|session expired|login required|please log in)",
    re.IGNORECASE,
)
_CLI_VERSION_RE = re.compile(r"\b(\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9._-]+)?)\b")
_SMOKE_BASE_ENV_KEYS = frozenset({"PATH", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "HOME", "USERPROFILE", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"})
_SMOKE_PROVIDER_ENV_KEYS: Mapping[str, frozenset[str]] = {
    "claude": frozenset({"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT", "CLAUDE_AUDIT_MODEL"}),
    "codex": frozenset({"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT", "CODEX_MODEL", "OPENAI_MODEL", "CODE_MOWER_CODEX_MODEL"}),
}
_HOST_RE, _NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z"), re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9._-]{1,100}\Z")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?\Z")
_ENV_LABEL_KEYS, _REQUIRED_ENV_KEYS = ("CODE_MOWER_RUNNER_LABELS", "ACTIONS_RUNNER_LABELS", "RUNNER_LABELS"), ("USER", "LOGNAME", "SHELL", "LANG")
_SYNC_ENV_EXACT_KEYS = frozenset({"PATH", "CODEX_AUDIT_VENV_PATH"})
_REMOTE_SSH_EXEC_SH = (
    'PATH="${PATH:-/usr/bin:/bin}:${HOME:+$HOME/.local/bin:}/opt/homebrew/bin:/usr/local/bin"; '
    'export PATH; '
    'if command -v "$1" >/dev/null 2>&1; then exec "$@"; fi; '
    'if [ -n "${HOME:-}" ] && [ -x "$HOME/.local/bin/$1" ]; then '
    'cmd="$HOME/.local/bin/$1"; shift; exec "$cmd" "$@"; fi; '
    'exec "$@"'
)
RunFn = Callable[..., subprocess.CompletedProcess[str]]
_REAL_SUBPROCESS_RUN = subprocess.run


class RunnerError(RuntimeError):
    """Raised when runner validation, discovery, upgrade, or onboarding fails."""


def validate_host(raw: str) -> str:
    if not isinstance(raw, str) or not raw or len(raw) > 253 or raw.startswith("-") or ".." in raw or raw.count("@") > 1 or any(c.isspace() or ord(c) < 32 for c in raw):
        raise RunnerError(f"invalid SSH host: {raw!r}")
    user, host = raw.split("@", 1) if "@" in raw else (None, raw)
    if (user is not None and not _NAME_RE.fullmatch(user)) or not _HOST_RE.fullmatch(host):
        raise RunnerError(f"invalid SSH host: {raw!r}")
    return raw


def validate_repo(raw: str) -> str:
    if not isinstance(raw, str) or not _REPO_RE.fullmatch(raw) or ".." in raw or raw.split("/", 1)[1] in {".", ".."}:
        raise RunnerError(f"invalid repository slug (expected owner/repo): {raw!r}")
    return raw


def validate_runner_name(raw: str) -> str:
    if not isinstance(raw, str) or not _NAME_RE.fullmatch(raw) or ".." in raw:
        raise RunnerError(f"invalid runner name: {raw!r}")
    return raw


def default_runner_labels() -> str:
    os_label = "macOS" if sys.platform == "darwin" else ("Linux" if sys.platform.startswith("linux") else ("Windows" if sys.platform in {"win32", "cygwin"} else None))
    mach = platform.machine().strip().lower()
    arch_label = "ARM64" if mach in {"arm64", "aarch64"} else ("X64" if mach in {"x86_64", "amd64", "x64"} else ("ARM" if mach in {"arm", "armv7l", "armv6l"} else None))
    return ",".join(p for p in ("self-hosted", os_label, arch_label, "code-mower-audit") if p)


def validate_labels(raw: str) -> list[str]:
    seen = list(dict.fromkeys(p.strip() for p in (raw.split(",") if isinstance(raw, str) else []) if p.strip()))
    if not seen or any(not _NAME_RE.fullmatch(x) or ".." in x for x in seen):
        raise RunnerError(f"invalid runner labels: {raw!r}")
    return seen


def validate_env_var(raw: str) -> str:
    if not isinstance(raw, str) or not _ENV_VAR_RE.fullmatch(raw):
        raise RunnerError(f"invalid repository variable name: {raw!r}")
    return raw


def validate_target(raw: str | None) -> str | None:
    if raw is None or (isinstance(raw, str) and raw.strip().lower() == "latest"):
        return None
    try:
        return validate_version(raw)
    except ValueError as exc:
        raise RunnerError(str(exc)) from exc


def _resolve_home(home: Path | None, env: Mapping[str, str] | None) -> Path | None:
    if home is not None or env is not None:
        return home if home is not None else (Path(v) if (v := str(env.get("HOME", "")).strip()) else None)
    try:
        return Path.home()
    except (RuntimeError, OSError) as exc:
        raise RunnerError(f"unable to resolve home directory: {exc}") from exc


def _expand_path(raw: str | Path, *, home: Path | None = None) -> Path:
    if not (text := str(raw).strip()) or any(c in text for c in ("\x00", "\r", "\n")):
        raise RunnerError(f"invalid path: {raw!r}")
    if text != "~" and not text.startswith("~/"):
        return Path(text)
    if (base := home if home is not None else _resolve_home(None, None)) is None:
        raise RunnerError("unable to expand '~' without HOME")
    return base if text == "~" else base / text[2:]


def _lstat(path: Path, kind: str | None = None) -> os.stat_result | None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RunnerError(f"cannot inspect path {path}: {exc}") from exc
    if kind in {"reg", "dir"}:
        check = stat.S_ISREG if kind == "reg" else stat.S_ISDIR
        return st if (not stat.S_ISLNK(st.st_mode) and check(st.st_mode)) else None
    return st


def _load_plist_checked(path: Path) -> tuple[os.stat_result | None, dict[str, Any] | None, str | None]:
    if not (st := _lstat(path, "reg")):
        return None, None, f"unreadable LaunchAgent plist ({path}): not a regular file"
    try:
        pl = plistlib.loads(path.read_bytes())
    except (OSError, plistlib.InvalidFileException, xml.parsers.expat.ExpatError, ValueError) as exc:
        return None, None, f"unreadable or malformed LaunchAgent plist ({path}): {exc}"
    if not isinstance(pl, dict):
        return None, None, f"malformed LaunchAgent plist ({path}): top-level object is not a dictionary"
    return st, pl, None


def _load_plist(path: Path) -> tuple[os.stat_result, dict[str, Any]] | None:
    st, pl, _ = _load_plist_checked(path)
    return (st, pl) if (st is not None and pl is not None) else None


def _run_proc(argv: Sequence[str], *, run: RunFn, timeout: float, label: str, env: Mapping[str, str] | None = None, cwd: str | None = None, scrub: str | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return run(list(argv), shell=False, capture_output=True, text=True, check=False, timeout=timeout, **({"env": env} if env is not None else {}), **({"cwd": cwd} if cwd is not None else {}))
    except (OSError, subprocess.SubprocessError) as exc:
        raise RunnerError(f"{label} failed: {str(exc).replace(scrub, '[REDACTED]') if scrub else exc}") from exc


def _validate_venv_dir(venv_path: Path) -> tuple[bool, Path | None, str | None]:
    if not _lstat(venv_path, "dir") or not _lstat(venv_path / "pyvenv.cfg", "reg") or not _lstat(bin_dir := venv_path / "bin", "dir"):
        return False, None, f"runner venv missing or not a Python virtual environment (requires pyvenv.cfg and bin/): {venv_path}"
    venv_abs = Path(os.path.abspath(str(venv_path)))
    for cand in (bin_dir / "python", bin_dir / "python3"):
        with suppress(OSError):
            if cand.is_file() and os.access(cand, os.X_OK) and Path(os.path.abspath(str(cand))).is_relative_to(venv_abs):
                return True, cand, None
    return False, None, f"runner venv executable python binary not found under {bin_dir}"


def _venv_root_from_python(raw: str | Path) -> tuple[Path | None, str | None]:
    raw_text = str(raw).strip()
    if not raw_text or any(c in raw_text for c in ("\x00", "\r", "\n")) or not os.path.isabs(raw_text):
        return None, f"invalid {RUNNER_PYTHON_ENV_KEY} ({raw!r}): must be an absolute path (runner .env does not expand ~ or relative paths)"
    py_path = Path(os.path.abspath(raw_text))
    if not _PYTHON_BIN_RE.fullmatch(py_path.name):
        return None, f"invalid {RUNNER_PYTHON_ENV_KEY} ({raw}): basename {py_path.name!r} is not a Python interpreter"
    if not (os.path.isfile(py_path) and os.access(py_path, os.X_OK)):
        return None, f"invalid {RUNNER_PYTHON_ENV_KEY} ({raw}): executable not found or not executable"
    root = py_path.parent.parent if py_path.parent.name in {"bin", "Scripts"} else py_path.parent
    try:
        ok, _, err = _validate_venv_dir(root)
    except RunnerError as exc:
        return None, f"invalid {RUNNER_PYTHON_ENV_KEY} ({raw}): {exc}"
    if not ok:
        return None, f"invalid {RUNNER_PYTHON_ENV_KEY} ({raw}): {err or 'not a valid Python virtual environment (requires pyvenv.cfg)'}"
    return root, None


def _default_required_env(env_map: Mapping[str, str]) -> dict[str, str]:
    user = str(env_map.get("USER") or env_map.get("LOGNAME") or "").strip()
    if not user:
        with suppress(OSError, KeyError):
            user = getpass.getuser()
    if not user and pwd is not None:
        with suppress(OSError, KeyError, AttributeError):
            user = pwd.getpwuid(os.getuid()).pw_name
    logname = str(env_map.get("LOGNAME") or user).strip()
    shell = str(env_map.get("SHELL") or "").strip()
    if not shell and pwd is not None:
        with suppress(OSError, KeyError, AttributeError):
            shell = pwd.getpwuid(os.getuid()).pw_shell
    shell = shell or ("/bin/zsh" if sys.platform == "darwin" else "/bin/bash")
    lang = str(env_map.get("LANG") or "").strip() or "en_US.UTF-8"
    return {k: v for k, v in (("USER", user), ("LOGNAME", logname), ("SHELL", shell), ("LANG", lang)) if v}


def resolve_runner_venv_path(*, venv_path: str | Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    env_map, base_home = (os.environ if env is None else env), _resolve_home(home, env)
    if venv_path is not None:
        return _expand_path(venv_path, home=base_home)
    if raw_venv := str(env_map.get(RUNNER_VENV_ENV_KEY, "")).strip():
        return _expand_path(raw_venv, home=base_home)
    if base_home is None:
        raise RunnerError("unable to resolve default runner venv path without HOME")
    primary, legacy = base_home / DEFAULT_VENV_REL, base_home / LEGACY_VENV_REL
    with suppress(RunnerError):
        if not _validate_venv_dir(primary)[0] and _validate_venv_dir(legacy)[0]:
            return legacy
    return primary


def _current_username() -> str:
    if pwd is not None:
        with suppress(OSError, KeyError, AttributeError):
            return pwd.getpwuid(os.geteuid() if hasattr(os, "geteuid") else os.getuid()).pw_name
    with suppress(OSError, KeyError):
        return getpass.getuser()
    return ""


def _is_code_mower_runner(runner: Mapping[str, Any], *, home: Path | None, runners_dir: Path | None = None) -> bool:
    if runner.get("python_path") or runner.get("invalid_code_mower_python") or runner.get("venv_path") or runner.get("venv_paths"):
        return True
    if any(isinstance(lbl, str) and lbl.lower() == "code-mower-audit" for lbl in (runner.get("labels") or ())):
        return True
    if r_dir := runner.get("directory"):
        r_real = Path(os.path.realpath(str(r_dir)))
        for root in (runners_dir, home / DEFAULT_RUNNERS_DIR if home is not None else None):
            if root is not None:
                with suppress(OSError, ValueError):
                    if r_real.is_relative_to(Path(os.path.realpath(str(root)))):
                        return True
    return False


def detect_local_runner_venv(*, env: Mapping[str, str] | None = None, home: Path | None = None, venv_path: str | Path | None = None) -> Path | None:
    env_map, base_home = (os.environ if env is None else env), _resolve_home(home, env)
    if venv_path is None:
        raw_env_venv = str(env_map.get(RUNNER_VENV_ENV_KEY, "")).strip()
        all_discovered = _discover_local_runners(home=base_home, runners_dir=None)[0] if (base_home is not None and not raw_env_venv) else []
        discovered = [r for r in all_discovered if _is_code_mower_runner(r, home=base_home)]
        if not discovered and base_home is None and not raw_env_venv:
            return None
        cand, conflicting, invalid_py = _resolve_discovered_venv(discovered, venv_path=None, env_map=env_map, base_home=base_home)
        if invalid_py:
            raise RunnerError(f"{'; '.join(invalid_py)}; fix the runner .env or pass --skip-runner-venv")
        if conflicting:
            raise RunnerError(f"multiple conflicting runner venv paths discovered ({', '.join(conflicting)}); upgrade with `code-mower runners upgrade --venv-path <path>` or pass --skip-runner-venv")
        configured_by_runner = bool(raw_env_venv) or any(r.get("venv_path") or r.get("venv_paths") for r in discovered)
        ok, _, err = _validate_venv_dir(cand)
        if not ok and configured_by_runner:
            raise RunnerError(err or f"invalid configured runner venv: {cand}")
        return cand if ok else None
    with suppress(RunnerError):
        return cand if _validate_venv_dir(cand := resolve_runner_venv_path(venv_path=venv_path, env=env, home=home))[0] else None
    return None


def _venv_has_dist_info(venv_path: Path | None, py_bin: Path | None = None) -> bool:
    root = py_bin.parent.parent if py_bin is not None else venv_path
    if root is None:
        return True
    py_glob = f"python{m.group(1)}" if (py_bin is not None and (m := re.fullmatch(r"python(\d+\.\d+)", py_bin.name))) else "python*"
    sites, names = (f"lib*/{py_glob}/site-packages", f"lib*/{py_glob}/dist-packages", "Lib/site-packages", "lib*/pypy*/site-packages"), ("code_mower", "code[_-]mower-[0-9]*.dist-info", "code[_-]mower.egg-info", "code[_-]mower-[0-9]*.egg-info", "code[_-]mower.egg-link", "__editable__.code[_-]mower-[0-9]*.pth")
    try:
        return not (root / "pyvenv.cfg").is_file() or any(True for s in sites for n in names for _ in root.glob(f"{s}/{n}"))
    except OSError:
        return True


def _probe_python_version_checked(py_bin: Path, *, run: RunFn | None = None, env: Mapping[str, str] | None = None, timeout: float = VERIFY_TIMEOUT, venv_path: Path | None = None) -> tuple[str | None, bool]:
    try:
        proc = (subprocess.run if run is None else run)([str(py_bin), "-P", "-m", "code_mower.cli", "--version"], shell=False, capture_output=True, text=True, check=False, timeout=timeout, env={k: v for k, v in (os.environ if env is None else env).items() if k != "PYTHONPATH"})
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None, False
    if proc.returncode == 0:
        if (m := VERSION_TOKEN_RE.search(proc.stdout or "")):
            with suppress(ValueError):
                return validate_version(m.group(1)), True
        return None, False
    return None, bool(re.search(r"No module named ['\"]code_mower['\"]", f"{proc.stderr or ''}\n{proc.stdout or ''}") and not _venv_has_dist_info(venv_path, py_bin))


def _probe_python_version(py_bin: Path, *, run: RunFn | None = None, env: Mapping[str, str] | None = None, timeout: float = VERIFY_TIMEOUT) -> str | None:
    return _probe_python_version_checked(py_bin, run=run, env=env, timeout=timeout)[0]


def probe_venv_version(venv_path: Path, *, run: RunFn | None = None, env: Mapping[str, str] | None = None) -> str | None:
    ok, py_bin, _ = _validate_venv_dir(venv_path)
    return _probe_python_version(py_bin, run=run, env=env) if (ok and py_bin is not None) else None


def _inspect_runner_dir(runner_dir: Path, *, service_type: str = "directory", service_name: str | None = None, session_create: bool = False, home: Path | None = None) -> dict[str, Any]:
    r_name = repo = gh_host = py_val = None
    labels, present = [], set()
    if _lstat(runner_dir / ".runner", "reg"):
        with suppress(OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            if isinstance(data := json.loads((runner_dir / ".runner").read_text(encoding="utf-8-sig")), dict):
                r_name = data["agentName"].strip() if isinstance(data.get("agentName"), str) and data["agentName"].strip() else None
                if isinstance(data.get("gitHubUrl"), str) and data["gitHubUrl"].strip():
                    with suppress(ValueError):
                        parsed_gh = urlsplit(data["gitHubUrl"].strip())
                        gh_host = (parsed_gh.hostname or "").lower() or None
                        parts = [p for p in parsed_gh.path.split("/") if p]
                        repo = "/".join(parts[:2]) if len(parts) >= 2 else (parts[0] if parts else None)
    env_read_err: str | None = None
    env_file = runner_dir / ".env"
    if _lstat(env_file) is not None:
        if not _lstat(env_file, "reg"):
            env_read_err = f"unreadable .env file ({env_file}): not a regular file"
        else:
            try:
                env_lines = env_file.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError) as exc:
                env_read_err = f"unreadable .env file ({env_file}): {exc}"
            else:
                for k, v in ((p.strip() for p in ln.split("=", 1)) for ln in (x.strip() for x in env_lines) if ln and not ln.startswith("#") and "=" in ln):
                    if v := v.strip("\"'"):
                        py_val = v if k == RUNNER_PYTHON_ENV_KEY else py_val
                        labels = [p.strip() for p in v.split(",") if p.strip()] if (k in _ENV_LABEL_KEYS and not labels) else labels
                        present.add(k) if k in _REQUIRED_ENV_KEYS else None
    venv_paths: list[str] = []
    invalid_py_err: str | None = None
    if py_val:
        py_root_path, py_err = _venv_root_from_python(py_val)
        if py_root_path is not None:
            venv_paths.append(os.path.abspath(str(py_root_path)))
        elif py_err is not None:
            invalid_py_err = py_err
    configured = bool(_lstat(runner_dir / ".runner", "reg") or _lstat(runner_dir / ".credentials", "reg"))
    return {"name": r_name or runner_dir.name, "directory": str(runner_dir), "repo": repo, "github_host": gh_host, "labels": labels, "service_type": service_type, "service_name": service_name, "session_create": session_create, "configured": configured, "venv_path": venv_paths[0] if venv_paths else None, "venv_paths": venv_paths, "python_path": py_val, "invalid_code_mower_python": invalid_py_err, "env_read_error": env_read_err, "missing_required_env": [] if env_read_err else [k for k in _REQUIRED_ENV_KEYS if k not in present]}


def _parse_systemd_working_dir(raw: str) -> str:
    text = raw.strip()
    if text.startswith("-"):
        text = text[1:].lstrip()
    if not text:
        return ""
    if text[0] in {"'", '"'}:
        try:
            parts = shlex.split(text)
            if len(parts) == 1:
                text = parts[0]
        except ValueError:
            text = text.strip("\"'")
    return text[1:].lstrip() if text.startswith("-/") else text


def _parse_systemd_service(text: str) -> tuple[str, str | None]:
    wd, svc_user, in_service = "", None, False
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith(("#", ";")):
            continue
        if ln.startswith("[") and ln.endswith("]"):
            in_service = ln == "[Service]"
            continue
        if not in_service or "=" not in ln:
            continue
        k, v = (p.strip() for p in ln.split("=", 1))
        if k == "WorkingDirectory" and not wd:
            wd = _parse_systemd_working_dir(v)
        elif k == "User" and svc_user is None and v:
            svc_user = v.strip("\"'")
    return wd, svc_user


def _discover_local_runners(*, home: Path | None, runners_dir: Path | None, systemd_dir: Path | None = None, system_systemd_dir: Path | None = None) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    by_dir, sc_plists, plist_errors = {}, [], []
    if (scan_dir := runners_dir if runners_dir is not None else (home / DEFAULT_RUNNERS_DIR if home else None)) is not None:
        try:
            children = sorted(scan_dir.iterdir())
        except FileNotFoundError as exc:
            if scan_dir.is_symlink():
                raise RunnerError(f"cannot inspect runners directory {scan_dir}: broken symlink") from exc
            children = []
        except OSError as exc:
            raise RunnerError(f"cannot inspect runners directory {scan_dir}: {exc}") from exc
        for child in children:
            if not (child.name.startswith(".") or child.name == "_cache") and _lstat(child, "dir"):
                has_marker = False
                for f in (".runner", ".env", "config.sh"):
                    try:
                        if stat.S_ISREG(os.stat(child / f).st_mode):
                            has_marker = True
                            break
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        raise RunnerError(f"cannot inspect runner directory {child}: {exc}") from exc
                if has_marker:
                    by_dir[os.path.abspath(str(child))] = _inspect_runner_dir(child, home=home)

    def _merge(wd: str, svc_type: str, svc_name: str, has_sc: bool = False, plist_path: str | None = None, unit_path: str | None = None) -> None:
        key = os.path.abspath(wd)
        extra = {**({"plist_path": plist_path} if plist_path else {}), **({"unit_path": unit_path} if unit_path else {})}
        if key in by_dir:
            by_dir[key].update({"service_type": svc_type, "service_name": svc_name, "session_create": has_sc, **extra})
        else:
            entry = _inspect_runner_dir(Path(wd), service_type=svc_type, service_name=svc_name, session_create=has_sc, home=home)
            by_dir[key] = {**entry, "name": entry["name"] if _lstat(Path(wd) / ".runner", "reg") else svc_name, **extra}

    if home is not None:
        launch_agents = home / "Library/LaunchAgents"
        try:
            plists = sorted(launch_agents / n for n in os.listdir(launch_agents) if n.startswith("actions.runner.") and n.endswith(".plist"))
        except FileNotFoundError as exc:
            if launch_agents.is_symlink():
                raise RunnerError(f"cannot inspect LaunchAgents directory {launch_agents}: broken symlink") from exc
            plists = []
        except OSError as exc:
            raise RunnerError(f"cannot inspect LaunchAgents directory {launch_agents}: {exc}") from exc
        for p in plists:
            _, pl, pl_err = _load_plist_checked(p)
            if pl_err is not None:
                plist_errors.append(pl_err)
                continue
            if pl is not None:
                sc_plists.append(str(p)) if (has_sc := pl.get("SessionCreate") is True) else None
                if wd := (pl["WorkingDirectory"] if isinstance(pl.get("WorkingDirectory"), str) and pl["WorkingDirectory"].strip() else (str(Path(pl["ProgramArguments"][0]).parent) if isinstance(pl.get("ProgramArguments"), list) and pl["ProgramArguments"] and isinstance(pl["ProgramArguments"][0], str) else "")):
                    _merge(wd, "launchd", str(pl.get("Label") or p.stem), has_sc, plist_path=str(p))
                else:
                    plist_errors.append(f"LaunchAgent plist {p.name} is missing WorkingDirectory/ProgramArguments")
    sd_dirs: list[Path] = []
    if systemd_dir is not None:
        sd_dirs.append(systemd_dir)
    elif home is not None:
        sd_dirs.append(home / ".config/systemd/user")
    sys_sd = system_systemd_dir if system_systemd_dir is not None else SYSTEM_SYSTEMD_DIR
    if sys_sd not in sd_dirs:
        sd_dirs.append(sys_sd)
    cur_uid = os.geteuid() if hasattr(os, "geteuid") else None
    is_root = cur_uid == 0
    cur_user = _current_username()
    allowed_users = {u for u in (cur_user, str(cur_uid) if cur_uid is not None else "") if u}
    for sd_dir in sd_dirs:
        try:
            units = sorted(sd_dir / n for n in os.listdir(sd_dir) if n.startswith("actions.runner.") and n.endswith(".service"))
        except FileNotFoundError as exc:
            if sd_dir.is_symlink():
                if sd_dir == sys_sd:
                    plist_errors.append(f"cannot inspect systemd directory {sd_dir}: broken symlink")
                    continue
                raise RunnerError(f"cannot inspect systemd directory {sd_dir}: broken symlink") from exc
            units = []
        except OSError as exc:
            if sd_dir == sys_sd:
                plist_errors.append(f"cannot inspect systemd directory {sd_dir}: {exc.__class__.__name__}")
                continue
            raise RunnerError(f"cannot inspect systemd directory {sd_dir}: {exc}") from exc
        for unit in units:
            wd, svc_user = "", None
            try:
                if not stat.S_ISREG(os.stat(unit).st_mode):
                    plist_errors.append(f"systemd unit {unit.name} is not a regular file")
                    continue
                wd, svc_user = _parse_systemd_service(unit.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError) as exc:
                plist_errors.append(f"cannot inspect systemd unit {unit.name}: {exc.__class__.__name__}")
                continue
            effective_user = svc_user if svc_user is not None else "root"
            if sd_dir == sys_sd and not is_root and effective_user not in allowed_users:
                continue
            if wd:
                _merge(wd, "systemd", unit.name, unit_path=str(unit))
            else:
                plist_errors.append(f"systemd unit {unit.name} is missing WorkingDirectory")
    return sorted(by_dir.values(), key=lambda r: (r["name"], r["directory"])), sc_plists, plist_errors


def _build_remote_ssh_command(argv: Sequence[str]) -> str:
    if argv and argv[0] == "code-mower":
        return shlex.join(["/bin/sh", "-c", _REMOTE_SSH_EXEC_SH, "sh", *argv])
    return shlex.join(argv)


def _run_ssh_json(host: str, remote_argv: Sequence[str], *, run: RunFn, extras: Mapping[str, str | Path | None] | None = None, timeout: float = SSH_TIMEOUT) -> dict[str, Any]:
    validated, argv = validate_host(host), list(remote_argv)
    for flag, val in ((f, str(v)) for f, v in (extras or {}).items() if v is not None):
        if not val.strip() or any(c in val for c in ("\x00", "\r", "\n")):
            raise RunnerError(f"invalid {flag}: {val!r}")
        argv.extend([flag, val])
    proc = _run_proc(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", validated, _build_remote_ssh_command(argv)], run=run, timeout=timeout, label=f"SSH command to {validated}")
    try:
        payload = json.loads(proc.stdout or "")
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        if proc.returncode == 0:
            return {**payload, "host": validated}
        if payload.get("ok") is False or payload.get("error"):
            return {**payload, "ok": False, "host": validated}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RunnerError(f"SSH command to {validated} failed: {detail[-1] if detail else f'exit code {proc.returncode}'}")
    raise RunnerError(f"invalid JSON returned from SSH host {validated}")


def _resolve_discovered_venv(runners: Sequence[Mapping[str, Any]], *, venv_path: str | Path | None, env_map: Mapping[str, str], base_home: Path | None, runners_dir: Path | None = None) -> tuple[Path, list[str], list[str]]:
    if venv_path is not None:
        return _expand_path(venv_path, home=base_home), [], []
    if raw_env_venv := str(env_map.get(RUNNER_VENV_ENV_KEY, "")).strip():
        return _expand_path(raw_env_venv, home=base_home), [], []
    active = [
        r for r in runners
        if _is_code_mower_runner(r, home=base_home, runners_dir=runners_dir)
        and (r.get("configured", True) or r.get("venv_paths") or r.get("venv_path") or r.get("invalid_code_mower_python") or r.get("env_read_error"))
    ]
    if not active:
        return resolve_runner_venv_path(env=env_map, home=base_home), [], []
    invalid_py = [
        *(f"runner {r['name']}: {r['env_read_error']}" for r in active if r.get("env_read_error")),
        *(f"runner {r['name']}: {r['invalid_code_mower_python']}" for r in active if r.get("invalid_code_mower_python")),
    ]
    needs_default = any(not (r.get("venv_paths") or r.get("venv_path") or r.get("invalid_code_mower_python") or r.get("env_read_error")) for r in active)
    default_abs = os.path.abspath(str(resolve_runner_venv_path(env=env_map, home=base_home))) if needs_default else ""
    collected: list[str] = []
    for r in active:
        r_paths = [os.path.abspath(str(_expand_path(p, home=base_home))) for p in (r.get("venv_paths") or ([r["venv_path"]] if r.get("venv_path") else []))]
        if r_paths:
            collected.extend(r_paths)
        elif not (r.get("invalid_code_mower_python") or r.get("env_read_error")):
            collected.append(default_abs)
    if not collected:
        return resolve_runner_venv_path(env=env_map, home=base_home), [], invalid_py
    by_real: dict[str, str] = {}
    for p in collected:
        by_real.setdefault(os.path.realpath(p), p)
    unique = list(by_real.values())
    if len(unique) > 1:
        return Path(unique[0]), unique, invalid_py
    return Path(unique[0]), [], invalid_py


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
    fd: int | None = None
    tmp: str | None = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.tmp.", dir=str(path.parent))
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fd = None
            fh.write(data)
        os.replace(tmp, path)
    except OSError as exc:
        if fd is not None:
            with suppress(OSError):
                os.close(fd)
        if tmp is not None:
            with suppress(OSError):
                os.unlink(tmp)
        raise RunnerError(f"failed to write {path}: {exc}") from exc


def run_runners_status(*, host: str | None = None, runners_dir: str | Path | None = None, venv_path: str | Path | None = None, home: Path | None = None, systemd_dir: Path | None = None, current_version: str = __version__, run: RunFn | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    runner = subprocess.run if run is None else run
    if host is not None:
        payload = _run_ssh_json(host, ["code-mower", "runners", "status", "--json"], run=runner, extras={"--runners-dir": runners_dir, "--venv-path": venv_path}, timeout=REMOTE_STATUS_SSH_TIMEOUT)
        if "claude_oauth_expires_at" in payload:
            payload["claude_oauth_expires_at"] = _sanitize_expires_at(payload.get("claude_oauth_expires_at"))
        return payload
    env_map, base_home = (os.environ if env is None else env), _resolve_home(home, env)
    exp_runners_dir = _expand_path(runners_dir, home=base_home) if runners_dir is not None else None
    runners, sc_plists, plist_errors = _discover_local_runners(home=base_home, runners_dir=exp_runners_dir, systemd_dir=systemd_dir)
    for r in runners:
        r["code_mower_runner"] = _is_code_mower_runner(r, home=base_home, runners_dir=exp_runners_dir)
    cm_runners = [r for r in runners if r["code_mower_runner"]]
    non_cm_plists = {r["plist_path"] for r in runners if not r["code_mower_runner"] and r.get("plist_path")}
    cm_sc_plists = [p for p in sc_plists if p not in non_cm_plists]
    resolved_venv, conflicting_venvs, _ = _resolve_discovered_venv(runners, venv_path=venv_path, env_map=env_map, base_home=base_home, runners_dir=exp_runners_dir)
    invalid_py_issues = [
        *(f"runner {r['name']}: {r['env_read_error']}" for r in cm_runners if r.get("env_read_error")),
        *(f"runner {r['name']}: {r['invalid_code_mower_python']}" for r in cm_runners if r.get("invalid_code_mower_python")),
    ]
    status_deadline = time.monotonic() + MAX_LOCAL_STATUS_SECONDS
    status_budget_exhausted = False

    def _probe_bounded(py: Path) -> str | None:
        nonlocal status_budget_exhausted
        rem = status_deadline - time.monotonic()
        if rem <= 0:
            status_budget_exhausted = True
            return None
        return _probe_python_version(py, run=runner, env=env_map, timeout=min(VERIFY_TIMEOUT, rem))

    venv_ok, resolved_py, venv_err = _validate_venv_dir(resolved_venv)
    venv_version = _probe_bounded(resolved_py) if (venv_ok and resolved_py is not None) else None
    drift = bool(venv_version and _parse_version(venv_version) != _parse_version(current_version))
    resolved_real = os.path.realpath(str(resolved_venv))
    resolved_py_key = os.path.abspath(str(resolved_py)) if (venv_ok and resolved_py is not None) else None
    py_cache: dict[str, str | None] = ({resolved_py_key: venv_version} if resolved_py_key is not None else {})
    other_venv_issues: list[str] = []
    for r in cm_runners:
        r_venv_str, r_py_str = r.get("venv_path"), r.get("python_path")
        if not r_venv_str or r.get("invalid_code_mower_python"):
            continue
        r_real = os.path.realpath(r_venv_str)
        r_ok, default_py, r_err = _validate_venv_dir(Path(r_venv_str))
        probe_py = Path(os.path.abspath(r_py_str)) if r_py_str else default_py
        py_key = os.path.abspath(str(probe_py)) if (r_ok and probe_py is not None) else None
        if py_key is not None and py_key not in py_cache:
            py_cache[py_key] = _probe_bounded(probe_py)
        r_ver = py_cache.get(py_key) if py_key is not None else None
        r["venv_version"] = r_ver
        same_venv = r_real == resolved_real
        if not same_venv:
            r["uses_different_venv"] = True
        diff_interp = not same_venv or (py_key is not None and py_key != resolved_py_key)
        if not r_ok:
            if not same_venv:
                other_venv_issues.append(f"runner {r['name']} venv ({r_venv_str}) is invalid: {r_err or 'missing'}")
        elif r_ver is None:
            if diff_interp:
                other_venv_issues.append(f"runner {r['name']} interpreter ({probe_py}) does not have code-mower installed")
        elif _parse_version(r_ver) != _parse_version(current_version) and diff_interp:
            drift = True
            other_venv_issues.append(f"runner {r['name']} interpreter ({probe_py}) version ({r_ver}) differs from CLI version ({current_version})")
    issues = [
        *([f"SessionCreate=true detected in {len(cm_sc_plists)} LaunchAgent plist(s) (blocks macOS Keychain)"] if cm_sc_plists else []),
        *plist_errors,
        *invalid_py_issues,
        *([f"multiple conflicting runner venv paths discovered ({', '.join(conflicting_venvs)}); pass --venv-path explicitly"] if conflicting_venvs else []),
        *(f"runner {r['name']} .env is missing {RUNNER_PYTHON_ENV_KEY}" for r in cm_runners if (r.get("configured") or r.get("service_type") != "directory") and not r.get("python_path") and not r.get("env_read_error")),
        *(f"runner {r['name']} .env is missing required service variables: {', '.join(r['missing_required_env'])}" for r in cm_runners if (r.get("configured") or r.get("service_type") != "directory") and r.get("missing_required_env")),
        *([venv_err or f"shared runner venv missing: {resolved_venv}"] if not venv_ok else ([f"code-mower not installed in runner venv: {resolved_venv}"] if venv_version is None else ([f"runner venv version ({venv_version}) differs from CLI version ({current_version})"] if _parse_version(venv_version) != _parse_version(current_version) else []))),
        *other_venv_issues,
        *([f"runner status probe exceeded overall {int(MAX_LOCAL_STATUS_SECONDS)}s timeout budget"] if status_budget_exhausted else []),
    ]
    claude_oauth_expires_at = _extract_claude_oauth_expires_at(base_home, cm_runners)
    return {"schema_version": SCHEMA_VERSION, "action": "status", "ok": True, "healthy": not issues, "strict_discovery": True, "host": "local", "cli_version": current_version, "venv_path": str(resolved_venv), "venv_exists": venv_ok, "venv_version": venv_version, "version_drift": drift, "runner_count": len(runners), "runners": runners, "session_create_plists": cm_sc_plists, "claude_oauth_expires_at": claude_oauth_expires_at, "issues": issues}


def _collect_venv_interpreters(resolved_venv: Path, py_bin: Path, discovered: Sequence[Mapping[str, Any]], *, env_map: Mapping[str, str], base_home: Path | None, include_runners: bool, runners_dir: Path | None = None) -> tuple[list[str], list[Path], list[Path]]:
    affected: list[str] = []
    configured_pys: list[Path] = []
    seen_py_keys: set[str] = set()
    target_keys = {os.path.abspath(str(resolved_venv)), os.path.realpath(str(resolved_venv))}
    default_keys: set[str] = set()
    with suppress(RunnerError):
        d_venv = resolve_runner_venv_path(env={k: v for k, v in env_map.items() if k != RUNNER_VENV_ENV_KEY}, home=base_home)
        default_keys = {os.path.abspath(str(d_venv)), os.path.realpath(str(d_venv))}
    for r in discovered:
        if not _is_code_mower_runner(r, home=base_home, runners_dir=runners_dir):
            continue
        r_raw = r.get("venv_paths") or ([r["venv_path"]] if r.get("venv_path") else [])
        r_keys = {k for p in r_raw for k in (os.path.abspath(str(_expand_path(p, home=base_home))), os.path.realpath(str(_expand_path(p, home=base_home))))} if r_raw else default_keys
        if target_keys & r_keys:
            if include_runners:
                affected.append(r["name"])
            if (r_py := r.get("python_path")) and not r.get("invalid_code_mower_python"):
                py_abs = os.path.abspath(str(r_py))
                if py_abs not in seen_py_keys:
                    seen_py_keys.add(py_abs)
                    configured_pys.append(Path(py_abs))
    target_pys: list[Path] = []
    seen_real: set[str] = set()
    for p in (*configured_pys, py_bin):
        r_key = os.path.realpath(str(p))
        if r_key not in seen_real:
            seen_real.add(r_key)
            target_pys.append(p)
    return affected, configured_pys, target_pys


def check_runner_venv_update(venv_path: Path, *, target: str, allow_downgrade: bool, run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> dict[str, Any]:
    validated_target, runner = validate_target(target), (subprocess.run if run is None else run)
    env_map, base_home = (os.environ if env is None else env), _resolve_home(home, env)
    venv_ok, py_bin, _ = _validate_venv_dir(venv_path)
    if not venv_ok or py_bin is None:
        return {"venv_path": str(venv_path), "status": "update_available", "current_version": None, "target_version": validated_target or target, "update_available": True}
    raw_discovered = _discover_local_runners(home=base_home, runners_dir=None)[0] if base_home is not None else []
    discovered = [r for r in raw_discovered if _is_code_mower_runner(r, home=base_home)]
    _, _, target_pys = _collect_venv_interpreters(venv_path, py_bin, discovered, env_map=env_map, base_home=base_home, include_runners=False)
    probes = {str(p): _probe_python_version_checked(p, run=runner, env=env_map, venv_path=venv_path) for p in target_pys}
    versions = {k: v for k, (v, _) in probes.items()}
    probe_failed = [k for k, (v, ok_p) in probes.items() if v is None and not ok_p]
    if not allow_downgrade and probe_failed:
        return {"ok": False, "status": "probe_failed", "venv_path": str(venv_path), "current_version": None, "target_version": validated_target or target, "update_available": False, "error": f"unable to determine installed code-mower version for {', '.join(probe_failed)} under --no-downgrade; refusing to risk implicit downgrade"}

    def _ver_ok(v: str | None) -> bool:
        return bool(validated_target and v is not None and (_parse_version(v) == _parse_version(validated_target) if allow_downgrade else _parse_version(v) >= _parse_version(validated_target)))

    failing = [v for v in versions.values() if not _ver_ok(v)]
    ahead = {p_str: v for p_str, v in versions.items() if not allow_downgrade and validated_target and v is not None and _parse_version(v) > _parse_version(validated_target)}
    avail = bool(failing)
    if ahead:
        max_ahead = max(ahead.values(), key=_parse_version)
        return {
            "ok": False,
            "status": "ahead_of_target",
            "venv_path": str(venv_path),
            "current_version": max_ahead if not avail else (None if any(v is None for v in failing) else min((v for v in failing if v is not None), key=_parse_version)),
            "target_version": validated_target or target,
            "update_available": avail,
            "version_drift": True,
            "ahead_interpreters": ahead,
            "error": f"runner venv ({max_ahead}) is ahead of target ({validated_target or target}); pass --version {validated_target or target} to pin explicitly or --skip-runner-venv",
        }
    if avail:
        non_null_fail = [v for v in failing if v is not None]
        cur_ver = None if len(non_null_fail) < len(failing) else min(non_null_fail, key=_parse_version)
    else:
        non_null = [v for v in versions.values() if v is not None]
        cur_ver = min(non_null, key=_parse_version) if non_null else None
    extra: dict[str, Any] = {"version_drift": True, "ahead_interpreters": ahead} if ahead else {}
    return {"venv_path": str(venv_path), "status": "update_available" if avail else "up_to_date", "current_version": cur_ver, "target_version": validated_target or target, "update_available": avail, **extra}


def upgrade_runner_venv(*, host: str | None = None, venv_path: str | Path | None = None, target: str | None = "latest", dry_run: bool = False, runners_dir: str | Path | None = None, home: Path | None = None, run: RunFn | None = None, env: Mapping[str, str] | None = None, include_runners: bool = True, allow_downgrade: bool = True, no_cache_dir: bool = True) -> dict[str, Any]:
    validated_target, runner = validate_target(target), (subprocess.run if run is None else run)
    if not allow_downgrade and validated_target is None:
        raise RunnerError("--no-downgrade requires an explicit --target version (not 'latest')")
    if host is not None:
        cache_flag = "--no-cache-dir" if no_cache_dir else "--allow-cache"
        try:
            return _run_ssh_json(host, ["code-mower", "runners", "upgrade", "--target", validated_target or "latest", "--json", *(["--dry-run"] if dry_run else []), *(["--no-downgrade"] if not allow_downgrade else []), cache_flag], run=runner, extras={"--runners-dir": runners_dir, "--venv-path": venv_path}, timeout=REMOTE_UPGRADE_SSH_TIMEOUT)
        except RunnerError as exc:
            if "unrecognized arguments" in str(exc) and cache_flag in str(exc):
                raise RunnerError(f"remote host {host} CLI does not support {cache_flag}; upgrade the remote CLI first") from exc
            raise
    env_map, base_home = (os.environ if env is None else env), _resolve_home(home, env)
    exp_runners_dir = _expand_path(runners_dir, home=base_home) if runners_dir is not None else None
    raw_discovered = _discover_local_runners(home=base_home, runners_dir=exp_runners_dir)[0] if (include_runners or venv_path is None or base_home is not None or runners_dir is not None) else []
    discovered = raw_discovered if include_runners else [r for r in raw_discovered if _is_code_mower_runner(r, home=base_home, runners_dir=exp_runners_dir)]
    resolved_venv, conflicting_venvs, invalid_py = _resolve_discovered_venv(discovered, venv_path=venv_path, env_map=env_map, base_home=base_home, runners_dir=exp_runners_dir)
    if invalid_py:
        raise RunnerError(f"{'; '.join(invalid_py)}; fix the runner .env or pass --venv-path explicitly")
    if conflicting_venvs:
        raise RunnerError(f"multiple conflicting runner venv paths discovered ({', '.join(conflicting_venvs)}); pass --venv-path explicitly")
    deadline, pre_key = time.monotonic() + MAX_LOCAL_UPGRADE_SECONDS, None

    def _rem_timeout(cap: float) -> float:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise RunnerError(f"runner venv upgrade exceeded overall {int(MAX_LOCAL_UPGRADE_SECONDS)}s timeout budget")
        return min(cap, rem)

    with ExitStack() as lock_stack:
        if not dry_run and resolved_venv.parent.is_dir() and (resolved_venv.exists() or _venv_lock_path(resolved_venv).exists()):
            try:
                pre_key = (lock_stack.enter_context(_venv_upgrade_lock(resolved_venv, timeout_seconds=_rem_timeout(UPGRADE_TIMEOUT))), os.path.realpath(str(resolved_venv)))[1]
            except (file_locks.FileLockError, OSError) as exc:
                if not (isinstance(exc, OSError) and exc.errno in {errno.EACCES, errno.EPERM, errno.EROFS}):
                    raise RunnerError(f"unable to lock runner venv {resolved_venv}: {exc}") from exc
        venv_ok, py_bin, venv_err = _validate_venv_dir(resolved_venv)
        if not venv_ok or py_bin is None:
            raise RunnerError(venv_err or f"invalid runner venv: {resolved_venv}")
        affected, configured_pys, target_pys = _collect_venv_interpreters(resolved_venv, py_bin, discovered, env_map=env_map, base_home=base_home, include_runners=include_runners, runners_dir=exp_runners_dir)
        if dry_run:
            return _execute_local_venv_upgrade(resolved_venv, validated_target, True, allow_downgrade, affected, target_pys, runner, env_map, _rem_timeout, no_cache_dir=no_cache_dir)
        lock_roots = sorted({os.path.realpath(str(v)): v for v in (resolved_venv, *(p.parent.parent for p in target_pys))}.items())
        try:
            [lock_stack.enter_context(_venv_upgrade_lock(lroot, timeout_seconds=_rem_timeout(UPGRADE_TIMEOUT))) for lkey, lroot in lock_roots if lkey != pre_key]
        except (file_locks.FileLockError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno in {errno.EACCES, errno.EPERM, errno.EROFS} and (ro := _execute_local_venv_upgrade(resolved_venv, validated_target, True, allow_downgrade, affected, target_pys, runner, env_map, _rem_timeout, no_cache_dir=no_cache_dir)).get("update_available") is not True:
                if ro.get("ok") is True and ro.get("update_available") is False:
                    return {**ro, "dry_run": False, "status": "up_to_date", "after_version": ro.get("before_version"), "command": None, "commands": []}
                if ro.get("ok") is False and ro.get("status") in {"ahead_of_target", "probe_failed"}:
                    return {**ro, "dry_run": False}
            raise RunnerError(f"unable to lock runner venv {resolved_venv}: {exc}") from exc
        return _execute_local_venv_upgrade(resolved_venv, validated_target, False, allow_downgrade, affected, target_pys, runner, env_map, _rem_timeout, no_cache_dir=no_cache_dir)


def _venv_lock_path(venv_path: Path) -> Path:
    real_v = Path(os.path.realpath(str(venv_path)))
    if not real_v.name:
        raise OSError(errno.EINVAL, "invalid runner venv path for locking")
    return real_v.parent / f".{real_v.name}.code-mower-upgrade.lock"


@contextmanager
def _venv_upgrade_lock(venv_path: Path, *, timeout_seconds: float) -> Iterator[None]:
    lock_path = _venv_lock_path(venv_path)
    lock_dir, flags, created = lock_path.parent, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), False
    if os.name == "nt":
        with file_locks.exclusive_file_lock(lock_path, timeout_seconds=timeout_seconds):
            yield
        return
    try:
        fd = os.open(lock_path, flags)
    except FileNotFoundError:
        try:
            fd, created = os.open(lock_path, flags | os.O_CREAT | os.O_EXCL, 0o666), True
        except FileExistsError:
            fd = os.open(lock_path, flags)
    with os.fdopen(fd, "r+", encoding="utf-8") as handle:
        if not stat.S_ISREG((st := os.fstat(handle.fileno())).st_mode):
            raise OSError(errno.EINVAL, "lock path is not a regular file")
        if created and st.st_nlink == 1:
            with suppress(AttributeError, OSError):
                ds, cur = os.stat(lock_dir), st.st_mode & 0o777
                os.fchown(handle.fileno(), -1, ds.st_gid) if (ds.st_mode & stat.S_IWGRP and st.st_gid != ds.st_gid) else None
                want = cur | (0o060 if (ds.st_mode & stat.S_IWGRP) else 0) | (0o006 if (ds.st_mode & stat.S_IWOTH) else 0)
                os.fchmod(handle.fileno(), want) if want != cur else None
        with file_locks.exclusive_handle_lock(handle, timeout_seconds=timeout_seconds):
            yield


def _execute_local_venv_upgrade(resolved_venv: Path, validated_target: str | None, dry_run: bool, allow_downgrade: bool, affected: list[str], target_pys: list[Path], runner: RunFn, env_map: Mapping[str, str], _rem_timeout: Callable[[float], float], *, no_cache_dir: bool = True) -> dict[str, Any]:
    before_probes = {str(p): _probe_python_version_checked(p, run=runner, env=env_map, timeout=_rem_timeout(VERIFY_TIMEOUT), venv_path=resolved_venv) for p in target_pys}
    before_versions = {k: v for k, (v, _) in before_probes.items()}
    probe_failed = [k for k, (v, ok_p) in before_probes.items() if v is None and not ok_p]
    non_null_before = [v for v in before_versions.values() if v is not None]
    before_version = min(non_null_before, key=_parse_version) if (len(non_null_before) == len(target_pys) and non_null_before) else None
    spec = f"{PACKAGE_NAME}=={validated_target}" if validated_target else PACKAGE_NAME

    def _cmd_for_py(p: Path) -> list[str]:
        return [str(p), "-P", "-m", "pip", "install", *(["--no-cache-dir"] if no_cache_dir else []), "--upgrade", spec]

    def _ver_ok(v: str | None) -> bool:
        return bool(validated_target and v is not None and (_parse_version(v) == _parse_version(validated_target) if allow_downgrade else _parse_version(v) >= _parse_version(validated_target)))

    need_upgrade = [p for p in target_pys if not _ver_ok(before_versions[str(p)])]
    ahead_before = {p_str: v for p_str, v in before_versions.items() if not allow_downgrade and validated_target and v is not None and _parse_version(v) > _parse_version(validated_target)}
    cmds = [_cmd_for_py(p) for p in (need_upgrade or target_pys)]
    base: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "action": "upgrade", "host": "local", "venv_path": str(resolved_venv), "target": validated_target or "latest", "dry_run": dry_run, "no_cache_dir": no_cache_dir, "before_version": before_version, "after_version": None, "command": cmds[0], "commands": cmds, "affected_runners": affected}
    if not allow_downgrade and probe_failed:
        return {**base, "ok": False, "status": "probe_failed", "command": None, "commands": [], "error": f"unable to determine installed code-mower version for {', '.join(probe_failed)} under --no-downgrade; refusing to risk implicit downgrade"}
    already_satisfied = bool(validated_target and not need_upgrade)
    if dry_run:
        if not allow_downgrade and ahead_before:
            max_ahead = max(ahead_before.values(), key=_parse_version)
            err = f"runner venv ({max_ahead}) is ahead of target ({validated_target}); refusing implicit downgrade — pass --version {validated_target} to pin explicitly or --skip-runner-venv" if already_satisfied else f"runner venv still has interpreter(s) ahead of target ({validated_target}): {max_ahead}; apply would upgrade behind interpreter(s) and still report ahead_of_target — pass --version {validated_target} to pin explicitly or --skip-runner-venv"
            return {**base, "ok": False, "status": "ahead_of_target", "after_version": max_ahead if already_satisfied else None, "command": None if already_satisfied else cmds[0], "commands": [] if already_satisfied else cmds, "update_available": not already_satisfied, "version_drift": True, "ahead_interpreters": ahead_before, "error": err}
        return {**base, "ok": True, "status": "dry_run", "command": None if already_satisfied else cmds[0], "commands": [] if already_satisfied else cmds, "update_available": not already_satisfied}
    if already_satisfied:
        if ahead_before:
            max_ahead = max(ahead_before.values(), key=_parse_version)
            return {**base, "ok": False, "status": "ahead_of_target", "after_version": max_ahead, "command": None, "commands": [], "version_drift": True, "ahead_interpreters": ahead_before, "error": f"runner venv ({max_ahead}) is ahead of target ({validated_target}); refusing implicit downgrade — pass --version {validated_target} to pin explicitly or --skip-runner-venv"}
        return {**base, "ok": True, "status": "up_to_date", "after_version": before_version, "command": None, "commands": []}
    for argv in cmds:
        proc = _run_proc(argv, run=runner, timeout=_rem_timeout(UPGRADE_TIMEOUT), label="runner venv upgrade", env={k: v for k, v in env_map.items() if k != "PYTHONPATH"})
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise RunnerError(f"runner venv upgrade failed: {detail[-1][:200] if detail else f'exit code {proc.returncode}'}")
    after_versions = {str(p): _probe_python_version(p, run=runner, env=env_map, timeout=_rem_timeout(VERIFY_TIMEOUT)) for p in target_pys}
    failed_after = [(p_str, ver) for p_str, ver in after_versions.items() if ver is None or (validated_target and not _ver_ok(ver))]
    if failed_after:
        bad_py, bad_ver = failed_after[0]
        return {**base, "ok": False, "status": "verification_failed", "after_version": bad_ver, "error": f"post-upgrade verification failed for {bad_py} in {resolved_venv} (expected {validated_target or 'installed'}, got {bad_ver or 'none'})"}
    non_null_after = [v for v in after_versions.values() if v is not None]
    after_version = min(non_null_after, key=_parse_version) if non_null_after else None
    ahead_after = {p_str: v for p_str, v in after_versions.items() if not allow_downgrade and validated_target and v is not None and _parse_version(v) > _parse_version(validated_target)}
    if ahead_after:
        max_ahead = max(ahead_after.values(), key=_parse_version)
        return {**base, "ok": False, "status": "ahead_of_target", "after_version": after_version, "version_drift": True, "ahead_interpreters": ahead_after, "error": f"runner venv still has interpreter(s) ahead of target ({validated_target}): {max_ahead}; pass --version {validated_target} to pin explicitly or --skip-runner-venv"}
    changed = any(before_versions[k] != after_versions[k] for k in after_versions)
    return {**base, "ok": True, "status": "updated" if changed else "up_to_date", "after_version": after_version}


def _annotate_remote_step(step: str, host: str) -> str:
    if step.startswith((f"On {host}:", "Local (or any host with gh auth):", "Repo config:")):
        return step
    if step.startswith("gh variable set "):
        return f"Local (or any host with gh auth): {step}"
    if step.startswith("Ensure owner_surface."):
        return f"Repo config: {step}"
    return f"On {host}: {step}"


def _annotate_remote_add_report(payload: dict[str, Any], host: str) -> dict[str, Any]:
    out = {**payload, "host": host}
    for key in ("manual_follow_up", "steps", "executed_steps"):
        if isinstance(vals := out.get(key), list):
            out[key] = [_annotate_remote_step(s, host) if isinstance(s, str) else s for s in vals]
    return out


_SYNC_ENV_HOST_PREFIX_RE = re.compile(r"^CLAUDE_AUDIT_MAX_[A-Z0-9]+(?:_[A-Z0-9]+)*\Z")
_SYNC_ENV_REPO_FLAGS_RE = re.compile(r"^LANE_[A-Z0-9]+(?:_[A-Z0-9]+)*_EXTRA_FLAGS\Z")
_SYNC_INT_RE, _SYNC_DEC_RE = re.compile(r"^[0-9]+\Z"), re.compile(r"^[0-9]+(?:\.[0-9]+)?\Z")
_SYNC_FLAG_BOOL = frozenset({"--verbose", "-v", "--quiet", "-q", "--no-color", "--json"})
_SYNC_FLAG_VAL = frozenset({"--model", "-m", "--reasoning-effort", "--effort", "--max-turns", "--max-budget-usd", "--output-format", "--color"})
_SYNC_FLAG_VAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}\Z")


def _is_syncable_env_key(key: str, *, include_repo_flags: bool = True) -> bool:
    return key in _SYNC_ENV_EXACT_KEYS or bool(_SYNC_ENV_HOST_PREFIX_RE.fullmatch(key)) or (include_repo_flags and bool(_SYNC_ENV_REPO_FLAGS_RE.fullmatch(key)))


def _safe_dir_stat(path: Path, *, is_target: bool) -> bool:
    try: st = os.stat(path)  # noqa: E701
    except OSError: return False  # noqa: E701
    if not stat.S_ISDIR(st.st_mode): return False  # noqa: E701
    if os.name == "posix":
        euid, safe_gids = (os.geteuid() if hasattr(os, "geteuid") else os.getuid()), ({0, 80} if sys.platform == "darwin" else {0})
        if st.st_uid not in {0, euid} or ((st.st_mode & stat.S_IWGRP) and st.st_gid not in safe_gids): return False  # noqa: E701
        if (st.st_mode & stat.S_IWOTH) and (is_target or not (st.st_mode & stat.S_ISVTX)): return False  # noqa: E701
    return True


def _resolve_safe_sync_path(raw: str, *, runners_root_real: Path, expect_dir: bool = True, allow_missing: bool = False) -> tuple[str | None, bool]:
    if not raw or raw != raw.strip() or any(c in raw for c in (os.pathsep, '"', "'", "\x00", "\r", "\n")) or not os.path.isabs(raw) or ".." in Path(raw).parts: return None, False  # noqa: E701
    if allow_missing and not os.path.lexists(raw): return None, True  # noqa: E701
    euid, queue, cur, hops = (os.geteuid() if hasattr(os, "geteuid") else os.getuid()) if os.name == "posix" else 0, list(Path(raw).parts[1:]), Path("/"), 0
    while queue:
        part = queue.pop(0)
        if part in {"", "."}: continue  # noqa: E701
        if part == "..": cur = cur.parent; continue  # noqa: E701, E702
        if not _safe_dir_stat(cur, is_target=False): return None, False  # noqa: E701
        nxt = cur / part
        try: lst = os.lstat(nxt)  # noqa: E701
        except OSError: return None, False  # noqa: E701
        if stat.S_ISLNK(lst.st_mode):
            if (hops := hops + 1) > 40 or not _safe_dir_stat(cur, is_target=True) or (os.name == "posix" and lst.st_uid not in {0, euid}): return None, False  # noqa: E701
            try: tgt = os.readlink(nxt)  # noqa: E701
            except OSError: return None, False  # noqa: E701
            if os.path.isabs(tgt): cur = Path("/")  # noqa: E701
            queue = [p for p in Path(tgt).parts if p not in {"/", "", "."}] + queue
        else:
            if queue and not _safe_dir_stat(nxt, is_target=False): return None, False  # noqa: E701
            cur = nxt
    try: final_st = os.lstat(cur)  # noqa: E701
    except OSError: return None, False  # noqa: E701
    if expect_dir:
        if not _safe_dir_stat(cur, is_target=True): return None, False  # noqa: E701
    elif not _safe_dir_stat(cur.parent, is_target=True) or not stat.S_ISREG(final_st.st_mode) or (os.name == "posix" and (final_st.st_uid not in {0, euid} or (final_st.st_mode & stat.S_IWOTH) or ((final_st.st_mode & stat.S_IWGRP) and final_st.st_gid not in ({0, 80} if sys.platform == "darwin" else {0})))): return None, False  # noqa: E701
    real_s = str(cur)
    if not real_s or real_s != real_s.strip() or any(c in real_s for c in (os.pathsep, '"', "'", "\x00", "\r", "\n")) or real_s != os.path.realpath(raw): return None, False  # noqa: E701
    with suppress(OSError, ValueError):
        chk = cur if expect_dir else cur.parent
        if chk.is_relative_to(runners_root_real) or (sys.platform == "darwin" and Path(str(chk).lower()).is_relative_to(Path(str(runners_root_real).lower()))) or (runners_root_real.exists() and any(os.path.samefile(anc, runners_root_real) for anc in (chk, *chk.parents))): return None, False  # noqa: E701
    return real_s, True


def _normalize_safe_extra_flags(raw: str) -> str | None:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}: text = text[1:-1].strip()  # noqa: E701
    try: toks = shlex.split(text)  # noqa: E701
    except ValueError: return None  # noqa: E701
    if not toks: return None  # noqa: E701
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok in _SYNC_FLAG_BOOL: i += 1  # noqa: E701
        elif tok in _SYNC_FLAG_VAL and i + 1 < len(toks) and _SYNC_FLAG_VAL_RE.fullmatch(toks[i + 1]): i += 2  # noqa: E701
        elif "=" in tok and (p := tok.split("=", 1))[0] in _SYNC_FLAG_VAL and _SYNC_FLAG_VAL_RE.fullmatch(p[1]): i += 1  # noqa: E701
        else: return None  # noqa: E701
    return " ".join(toks)


def _normalize_sync_env_value(key: str, raw: str, *, runners_root_real: Path) -> str | None:
    val = raw.strip()
    if not val or any(c in val for c in ("\x00", "\r", "\n")): return None  # noqa: E701
    if key == "PATH":
        kept_dirs: list[str] = []
        for p in val.split(os.pathsep):
            safe_d, ok_d = _resolve_safe_sync_path(p, runners_root_real=runners_root_real, allow_missing=True)
            if not ok_d: return None  # noqa: E701
            if safe_d: kept_dirs.append(safe_d)  # noqa: E701
        return os.pathsep.join(dict.fromkeys(kept_dirs)) if kept_dirs else None
    if key == "CODEX_AUDIT_VENV_PATH":
        safe_v, ok_v_dir = _resolve_safe_sync_path(val, runners_root_real=runners_root_real)
        if not ok_v_dir or not safe_v: return None  # noqa: E701
        try: ok_v, py_bin, _ = _validate_venv_dir(Path(safe_v))  # noqa: E701
        except (RunnerError, OSError): return None  # noqa: E701
        if not ok_v or py_bin is None or py_bin.name != "python": return None  # noqa: E701
        return safe_v if _resolve_safe_sync_path(os.path.abspath(str(py_bin)), runners_root_real=runners_root_real, expect_dir=False)[0] else None
    if _SYNC_ENV_HOST_PREFIX_RE.fullmatch(key):
        num = val[1:-1].strip() if (len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}) else val
        return num if (_SYNC_DEC_RE if key.endswith("_USD") else _SYNC_INT_RE).fullmatch(num) and float(num) > 0 else None
    return _normalize_safe_extra_flags(val) if _SYNC_ENV_REPO_FLAGS_RE.fullmatch(key) else None


def _read_syncable_env_file(env_path: Path, *, include_repo_flags: bool = True, runners_root_real: Path) -> dict[str, str]:
    try: st = _lstat(env_path, "reg")  # noqa: E701
    except (RunnerError, OSError): return {}  # noqa: E701
    if not st or (os.name == "posix" and (st.st_uid != (os.geteuid() if hasattr(os, "geteuid") else os.getuid()) or (st.st_mode & 0o022))): return {}  # noqa: E701
    try: lines = env_path.read_text(encoding="utf-8").splitlines()  # noqa: E701
    except (OSError, UnicodeDecodeError): return {}  # noqa: E701
    synced: dict[str, str] = {}
    for ln in (x.strip() for x in lines):
        if not ln or ln.startswith("#") or "=" not in ln: continue  # noqa: E701
        k, v = (p.strip() for p in ln.split("=", 1))
        if _is_syncable_env_key(k, include_repo_flags=include_repo_flags):
            if (norm_v := _normalize_sync_env_value(k, v, runners_root_real=runners_root_real)) is not None: synced[k] = norm_v  # noqa: E701
            else: synced.pop(k, None)  # noqa: E701
    return synced


def _select_sibling_sync_env(runners_list: Sequence[Mapping[str, Any]], *, target_repo: str, target_dir_real: str, resolved_venv: Path, home: Path | None, runners_dir: Path | None, exclude_keys: set[str] | frozenset[str] = frozenset()) -> tuple[str | None, dict[str, str]]:
    if runners_dir is None: return None, {}  # noqa: E701
    try: venv_real, root_real, target_repo_norm = os.path.realpath(str(resolved_venv)), Path(os.path.realpath(str(runners_dir))), target_repo.lower()  # noqa: E701
    except OSError: return None, {}  # noqa: E701
    eff_exclude = set(exclude_keys) | ({"CLAUDE_AUDIT_MAX_DIFF_BYTES", "CLAUDE_AUDIT_MAX_DIFF_HARD_LIMIT_BYTES"} if exclude_keys & {"CLAUDE_AUDIT_MAX_DIFF_BYTES", "CLAUDE_AUDIT_MAX_DIFF_HARD_LIMIT_BYTES"} else set())
    target_owner, candidates, euid = target_repo_norm.split("/", 1)[0], [], (os.geteuid() if hasattr(os, "geteuid") else os.getuid()) if os.name == "posix" else 0
    for r in runners_list:
        try:
            r_dir = r.get("directory")
            if not isinstance(r_dir, str) or not r_dir or not (r_st := _lstat(Path(r_dir), "dir")) or not (rn_st := _lstat(Path(r_dir) / ".runner", "reg")) or (os.name == "posix" and any(st.st_uid != euid or (st.st_mode & 0o022) for st in (r_st, rn_st))) or (r_real := os.path.realpath(r_dir)) == target_dir_real or Path(r_real).parent != root_real or not _is_code_mower_runner(r, home=home, runners_dir=runners_dir): continue  # noqa: E701
            if not r.get("configured") or not r.get("python_path") or not r.get("venv_path") or os.path.realpath(str(r["venv_path"])) != venv_real or r.get("env_read_error") or r.get("invalid_code_mower_python") or r.get("missing_required_env") or r.get("session_create"): continue  # noqa: E701
            sib_repo, sib_host = str(r.get("repo") or "").strip().lower(), str(r.get("github_host") or "").strip().lower()
            sib_owner = sib_repo.split("/", 1)[0] if sib_repo else ""
            if sib_host != "github.com" or not sib_owner or sib_owner != target_owner: continue  # noqa: E701
            same_repo = sib_repo == target_repo_norm
            vals = {k: v for k, v in _read_syncable_env_file(Path(r_dir) / ".env", include_repo_flags=same_repo, runners_root_real=root_real).items() if k not in eff_exclude}
            if "CLAUDE_AUDIT_MAX_DIFF_BYTES" in vals and "CLAUDE_AUDIT_MAX_DIFF_HARD_LIMIT_BYTES" in vals and int(vals["CLAUDE_AUDIT_MAX_DIFF_BYTES"]) > int(vals["CLAUDE_AUDIT_MAX_DIFF_HARD_LIMIT_BYTES"]):
                vals.pop("CLAUDE_AUDIT_MAX_DIFF_BYTES", None); vals.pop("CLAUDE_AUDIT_MAX_DIFF_HARD_LIMIT_BYTES", None)  # noqa: E702
            if "LANE_CLAUDE_EXTRA_FLAGS" in vals and (("CLAUDE_AUDIT_MAX_BUDGET_USD" in eff_exclude and "--max-budget-usd" in vals["LANE_CLAUDE_EXTRA_FLAGS"]) or ("CLAUDE_AUDIT_MAX_TURNS" in eff_exclude and "--max-turns" in vals["LANE_CLAUDE_EXTRA_FLAGS"])): vals.pop("LANE_CLAUDE_EXTRA_FLAGS", None)  # noqa: E701
            if vals: candidates.append(((0 if same_repo else 1, -len(vals), r_name := str(r.get("name") or Path(r_dir).name), r_dir), r_name, vals))  # noqa: E701
        except (RunnerError, OSError): continue  # noqa: E701
    return (min(candidates, key=lambda item: item[0])[1:]) if candidates else (None, {})


def _existing_env_keys(env_path: Path) -> set[str]:
    if not _lstat(env_path, "reg"): return set()  # noqa: E701
    try: lines = env_path.read_text(encoding="utf-8").splitlines()  # noqa: E701
    except (OSError, UnicodeDecodeError): return set()  # noqa: E701
    return {k for ln in (x.strip() for x in lines) if ln and not ln.startswith("#") and "=" in ln and (k := ln.split("=", 1)[0].strip())}


def run_runners_add(*, repo: str, name: str, labels: str | None = None, enabled_var: str = DEFAULT_ENABLED_VAR, host: str | None = None, runners_dir: str | Path | None = None, venv_path: str | Path | None = None, replace: bool = False, dry_run: bool = False, home: Path | None = None, run: RunFn | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    valid_repo, valid_name, valid_enabled_var = validate_repo(repo), validate_runner_name(name), validate_env_var(enabled_var)
    explicit_labels = validate_labels(labels) if labels is not None else None
    runner = subprocess.run if run is None else run
    if host is not None:
        validated_host = validate_host(host)
        remote_argv = ["code-mower", "runners", "add", "--repo", valid_repo, "--name", valid_name, "--json", *(["--labels", ",".join(explicit_labels)] if explicit_labels is not None else []), *(["--replace"] if replace else []), *(["--dry-run"] if dry_run else [])]
        payload = _run_ssh_json(validated_host, remote_argv, run=runner, extras={"--runners-dir": runners_dir, "--venv-path": venv_path, "--enabled-var": valid_enabled_var if valid_enabled_var != DEFAULT_ENABLED_VAR else None}, timeout=REMOTE_UPGRADE_SSH_TIMEOUT)
        return _annotate_remote_add_report(payload, validated_host)
    valid_labels = explicit_labels if explicit_labels is not None else validate_labels(default_runner_labels())
    if not any(lbl.lower() == "self-hosted" for lbl in valid_labels):
        valid_labels = ["self-hosted", *valid_labels]
    env_map, base_home = (os.environ if env is None else env), _resolve_home(home, env)
    root_dir = _expand_path(runners_dir, home=base_home) if runners_dir is not None else (base_home / DEFAULT_RUNNERS_DIR if base_home else Path(DEFAULT_RUNNERS_DIR))
    runner_dir = root_dir / valid_name
    runner_dir_abs = str(runner_dir.resolve())
    runner_dir_real = os.path.realpath(str(runner_dir))
    env_file_abs = str(runner_dir.resolve() / ".env")
    try: discovered_all = _discover_local_runners(home=base_home, runners_dir=root_dir)[0]  # noqa: E701
    except RunnerError:
        if venv_path is None: raise  # noqa: E701
        discovered_all = []
    existing_runners = [
        r for r in (discovered_all if venv_path is None else [])
        if os.path.realpath(r["directory"]) != runner_dir_real and _is_code_mower_runner(r, home=base_home, runners_dir=root_dir) and (r.get("configured") or r.get("venv_paths") or r.get("invalid_code_mower_python") or r.get("env_read_error"))
    ]
    resolved_venv_raw, conflicting_venvs, invalid_py = _resolve_discovered_venv(existing_runners, venv_path=venv_path, env_map=env_map, base_home=base_home, runners_dir=root_dir)
    if invalid_py:
        raise RunnerError(f"{'; '.join(invalid_py)}; pass --venv-path explicitly")
    if conflicting_venvs:
        raise RunnerError(f"multiple conflicting runner venv paths discovered ({', '.join(conflicting_venvs)}); pass --venv-path explicitly")
    resolved_venv = Path(os.path.abspath(str(resolved_venv_raw)))
    target_pre_keys = _existing_env_keys(runner_dir / ".env")
    sibling_name, sibling_sync_env = _select_sibling_sync_env(discovered_all, target_repo=valid_repo, target_dir_real=runner_dir_real, resolved_venv=resolved_venv, home=base_home, runners_dir=root_dir, exclude_keys=target_pre_keys)
    planned_sync_keys = sorted(sibling_sync_env)
    synced_env_from = sibling_name if planned_sync_keys else None
    labels_csv = ",".join(valid_labels)
    config_argv = ["./config.sh", "--unattended", "--url", f"https://github.com/{valid_repo}", "--name", valid_name, "--labels", labels_csv, *(["--replace"] if replace else [])]
    venv_ok, py_bin, venv_err = _validate_venv_dir(resolved_venv)
    venv_python = os.path.abspath(str(py_bin)) if py_bin is not None else os.path.abspath(str(resolved_venv / "bin/python"))
    is_macos = sys.platform == "darwin"
    sync_note = f", sync shared env ({', '.join(planned_sync_keys)}) from sibling {synced_env_from}" if synced_env_from else ""
    auto_steps = [
        f"gh api -X POST repos/{valid_repo}/actions/runners/registration-token  # ACTIONS_RUNNER_INPUT_TOKEN env, never argv",
        f"cd {shlex.quote(runner_dir_abs)} && {shlex.join(config_argv)}",
        f"set {RUNNER_PYTHON_ENV_KEY}={venv_python}, CODE_MOWER_RUNNER_LABELS={labels_csv}, and required service env vars (USER/LOGNAME/SHELL/LANG){sync_note} in {env_file_abs} (mode 0600)",
        *(["strip SessionCreate=true from matching macOS LaunchAgent plist if present"] if is_macos else []),
    ]
    quoted_runner_dir = shlex.quote(runner_dir_abs)
    svc_prefix = "" if is_macos else "sudo "
    expected_labels_jq = json.dumps(valid_labels)
    expected_labels_lower_jq = json.dumps([lbl.lower() for lbl in valid_labels])
    gh_jq = f'any(.runners[]; .name == "{valid_name}" and .status == "online" and ((.labels | map(.name | ascii_downcase)) as $l | {expected_labels_lower_jq} | all(. as $e | $l | index($e) != null))) | if . then "ok" else empty end'
    status_cmd = f"code-mower runners status --runners-dir {shlex.quote(str(root_dir.resolve()))} --venv-path {shlex.quote(str(resolved_venv))} --json"
    status_gate = f"{status_cmd} | python3 -c \"import json,sys; sys.exit(0 if json.load(sys.stdin).get('healthy') is True else 1)\""
    enabled_var_note = f", and set owner_surface.local_audit_runner_enabled_var: {valid_enabled_var}" if valid_enabled_var != DEFAULT_ENABLED_VAR else ""
    manual_follow_up = [
        f"cd {quoted_runner_dir} && {svc_prefix}./svc.sh install",
        *([f"for plist in ~/Library/LaunchAgents/actions.runner.*.plist; do [ \"$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' \"$plist\" 2>/dev/null)\" = {quoted_runner_dir} ] && /usr/libexec/PlistBuddy -c 'Delete :SessionCreate' \"$plist\" 2>/dev/null || true; done  # macOS: remove SessionCreate from this runner's plist only before starting"] if is_macos else []),
        f"cd {quoted_runner_dir} && {svc_prefix}./svc.sh start",
        f"Ensure owner_surface.local_audit_runner_labels in code-mower.yml matches {expected_labels_jq}, owner_surface.local_audit_runner_label is present in local_audit_runner_labels{enabled_var_note}, and regenerate workflows (`code-mower init --apply` or `code-mower upgrade`) before enabling dispatch",
        f"{status_gate} && code-mower doctor /path/to/code-mower.yml --runner --runner-env-file {shlex.quote(env_file_abs)} && gh api --paginate repos/{valid_repo}/actions/runners --jq {shlex.quote(gh_jq)} | grep -qx ok  # fails non-zero unless healthy, online, and all expected labels are present",
        f"gh variable set {valid_enabled_var} --body true --repo {valid_repo}",
    ]
    base: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "action": "add", "host": "local", "repo": valid_repo, "name": valid_name, "labels": valid_labels, "enabled_var": valid_enabled_var, "runner_dir": runner_dir_abs, "venv_path": str(resolved_venv), "python_path": venv_python, "venv_valid": venv_ok, "dry_run": dry_run, "replace": replace, "token_minted": False, "env_written": False, "synced_env_from": synced_env_from, "synced_env_keys": planned_sync_keys, "config_executed": False, "session_create_stripped": [], "executed_steps": [], "manual_follow_up": manual_follow_up, "steps": [*auto_steps, *manual_follow_up]}
    if dry_run:
        return {**base, "ok": True, "status": "dry_run"}
    if _lstat(runner_dir) is not None and not _lstat(runner_dir, "dir"):
        raise RunnerError(f"runner path is not a regular directory: {runner_dir}")
    if not _lstat(cfg := runner_dir / "config.sh", "reg"):
        raise RunnerError(f"RUNNER_BINARIES_MISSING: config.sh not found in {runner_dir}; extract the GitHub Actions runner tarball into {runner_dir} first")
    if _lstat(runner_dir / ".runner") is not None or _lstat(runner_dir / ".credentials") is not None:
        raise RunnerError(f"runner directory is already locally configured ({runner_dir}); run `./config.sh remove` first before re-registering (--replace only replaces an existing server-side runner name from an unconfigured directory)")
    if _lstat(env_path := runner_dir / ".env") is not None:
        if not _lstat(env_path, "reg"):
            raise RunnerError(f"refusing to write non-regular or symlink runner .env: {env_path}")
        try:
            env_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RunnerError(f"failed to read existing {env_path}: {exc}") from exc
    if not venv_ok:
        raise RunnerError(venv_err or f"invalid shared runner venv: {resolved_venv}")
    if probe_venv_version(resolved_venv, run=runner, env=env_map) is None:
        raise RunnerError(f"VENV_UNPROVISIONED: code-mower runtime is not installed in {resolved_venv}; install it first (e.g. `{venv_python} -m pip install code-mower`)")
    if (proc := _run_proc(["gh", "api", "-X", "POST", f"repos/{valid_repo}/actions/runners/registration-token"], run=runner, timeout=GH_TIMEOUT, label="gh api registration-token")).returncode != 0:
        raise RunnerError(f"gh api failed to mint registration token for {valid_repo} (exit code {proc.returncode})")
    try:
        token = (json.loads(proc.stdout or "") or {}).get("token")
    except (json.JSONDecodeError, AttributeError) as exc:
        raise RunnerError("gh api returned invalid JSON for registration token") from exc
    if not isinstance(token, str) or not (token := token.strip()) or any(c in token for c in ("\r", "\n")):
        raise RunnerError("gh api response did not include a valid registration token")
    runner_dir_abs, cfg_abs = str(runner_dir.resolve()), str(cfg.resolve())
    if (proc := _run_proc([cfg_abs, *config_argv[1:]], run=runner, timeout=UPGRADE_TIMEOUT, label="config.sh", cwd=runner_dir_abs, env={**env_map, "ACTIONS_RUNNER_INPUT_TOKEN": token}, scrub=token)).returncode != 0:
        raise RunnerError(f"config.sh failed with exit code {proc.returncode}")
    if _lstat(env_path) is not None and not _lstat(env_path, "reg"):
        raise RunnerError(f"refusing to write non-regular or symlink runner .env: {env_path}")
    try:
        existing_lines = env_path.read_text(encoding="utf-8").splitlines() if _lstat(env_path, "reg") else []
    except (OSError, UnicodeDecodeError) as exc:
        raise RunnerError(f"failed to read {env_path}: {exc}") from exc
    present_req: set[str] = set()
    existing_keys: set[str] = set()
    kept: list[str] = []
    for ln in existing_lines:
        stripped_ln = ln.strip()
        if stripped_ln and not stripped_ln.startswith("#") and "=" in stripped_ln:
            k, v = (p.strip() for p in stripped_ln.split("=", 1))
            if k in {RUNNER_PYTHON_ENV_KEY, "CODE_MOWER_RUNNER_LABELS"}:
                continue
            if k in _REQUIRED_ENV_KEYS:
                if v.strip("\"'"):
                    present_req.add(k)
                else:
                    continue
            existing_keys.add(k)
        kept.append(ln)
    req_defaults = [f"{k}={v}" for k, v in _default_required_env(env_map).items() if k not in present_req]
    try: live_siblings = _discover_local_runners(home=base_home, runners_dir=root_dir)[0]  # noqa: E701
    except (RunnerError, OSError): live_siblings = []  # noqa: E701
    actual_sync_from, actual_sync_env = _select_sibling_sync_env(live_siblings, target_repo=valid_repo, target_dir_real=runner_dir_real, resolved_venv=resolved_venv, home=base_home, runners_dir=root_dir, exclude_keys=existing_keys | target_pre_keys)
    actual_sync_keys = sorted(actual_sync_env)
    synced_lines = [f"{k}={actual_sync_env[k]}" for k in actual_sync_keys]
    _atomic_write(env_path, ("\n".join([*kept, *req_defaults, *synced_lines, f"{RUNNER_PYTHON_ENV_KEY}={venv_python}", f"CODE_MOWER_RUNNER_LABELS={labels_csv}"]) + "\n").encode("utf-8"), 0o600)
    stripped: list[str] = []
    for p in sorted((base_home / "Library/LaunchAgents").glob("actions.runner.*.plist")) if (base_home and (base_home / "Library/LaunchAgents").is_dir()) else ():
        if (loaded := _load_plist(p)) and loaded[1].get("SessionCreate") is True and isinstance(loaded[1].get("WorkingDirectory"), str) and os.path.realpath(loaded[1]["WorkingDirectory"]) == runner_dir_abs:
            loaded[1].pop("SessionCreate", None)
            _atomic_write(p, plistlib.dumps(loaded[1]), stat.S_IMODE(loaded[0].st_mode))
            stripped.append(str(p))
    actual_sync_note = f", synced shared env ({', '.join(actual_sync_keys)}) from sibling {actual_sync_from}" if actual_sync_from else ""
    env_step = f"set {RUNNER_PYTHON_ENV_KEY}={venv_python}, CODE_MOWER_RUNNER_LABELS={labels_csv}, and required service env vars (USER/LOGNAME/SHELL/LANG){actual_sync_note} in {env_file_abs} (mode 0600)"
    executed = [*auto_steps[:2], env_step, *([f"stripped SessionCreate from {', '.join(stripped)}"] if stripped else [])]
    return {**base, "ok": True, "status": "configured", "token_minted": True, "env_written": True, "synced_env_from": actual_sync_from, "synced_env_keys": actual_sync_keys, "config_executed": True, "session_create_stripped": stripped, "executed_steps": executed, "steps": executed}


def validate_smoke_providers(raw: str | Sequence[str] | None) -> list[str]:
    if raw is None:
        return list(SMOKE_PROVIDERS)
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    if not items or any(not isinstance(item, str) for item in items):
        raise RunnerError(f"invalid smoke providers: {raw!r}")
    seen = list(dict.fromkeys(item.strip().lower() for item in items if item.strip()))
    if not seen or any(p not in SMOKE_PROVIDERS for p in seen):
        raise RunnerError(f"unsupported smoke provider(s) in {raw!r}; allowed: {', '.join(SMOKE_PROVIDERS)}")
    return seen


def validate_smoke_timeout(raw: float | int) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise RunnerError(f"invalid smoke timeout: {raw!r}")
    val = float(raw)
    if not math.isfinite(val) or val <= 0 or val > MAX_SMOKE_TIMEOUT:
        raise RunnerError(f"smoke timeout must be between 0 and {int(MAX_SMOKE_TIMEOUT)}s: {raw!r}")
    return val


def _is_auth_error_text(text: str) -> bool:
    return bool(text and _AUTH_ERROR_RE.search(text))


def _codex_stdout_is_ok(stdout: str) -> bool:
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    return bool(lines) and lines[-1].rstrip(".!").lower() == "ok"


def _run_isolated_subprocess(argv: Sequence[str], *, timeout: float, env: Mapping[str, str], cwd: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.Popen(list(argv), shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=dict(env), cwd=cwd, start_new_session=(os.name == "posix"))
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException:
        if os.name == "posix":
            with suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        with suppress(OSError):
            proc.kill()
        with suppress(OSError, subprocess.SubprocessError):
            proc.communicate(timeout=5)
        raise
    return subprocess.CompletedProcess(list(argv), proc.returncode, stdout, stderr)


def _exec_smoke_cmd(provider: str, argv: Sequence[str], *, run: RunFn, timeout: float, env: Mapping[str, str], cwd: str, started: float, isolated_home: str, timeout_label: float, version: str | None = None) -> tuple[subprocess.CompletedProcess[str] | None, dict[str, Any] | None]:
    try:
        proc = _run_isolated_subprocess(argv, timeout=timeout, env=env, cwd=cwd) if run is _REAL_SUBPROCESS_RUN else run(list(argv), shell=False, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=timeout, env=dict(env), cwd=cwd, stdin=subprocess.DEVNULL)
        return proc, None
    except subprocess.TimeoutExpired: return None, _smoke_result(provider, "timeout", f"{provider} smoke probe timed out after {timeout_label:g}s", started, isolated_home=isolated_home, version=version)  # noqa: E701
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT: return None, _smoke_result(provider, "binary_missing", f"{provider} binary not found on PATH", started, isolated_home=isolated_home, version=version)  # noqa: E701
        return None, _smoke_result(provider, "error", f"{provider} smoke probe failed to launch", started, isolated_home=isolated_home, version=version)
    except subprocess.SubprocessError: return None, _smoke_result(provider, "error", f"{provider} smoke probe subprocess failed", started, isolated_home=isolated_home, version=version)  # noqa: E701


def _smoke_result(provider: str, status: str, detail: str, started: float, *, isolated_home: str, exit_code: int | None = None, version: str | None = None) -> dict[str, Any]:
    return {"provider": provider, "ok": status == "ok", "status": status, "detail": detail, "duration_ms": max(0, int((time.monotonic() - started) * 1000)), "isolated_home": isolated_home, **({"version": version} if version else {}), **({"exit_code": exit_code} if exit_code is not None else {})}


def _run_with_smoke_tmp(provider: str, fn: Callable[[Path, float], dict[str, Any]]) -> dict[str, Any]:
    started = time.monotonic()
    try: tmp_root = Path(tempfile.mkdtemp(prefix=f"code-mower-smoke-{provider}-"))  # noqa: E701
    except OSError: return _smoke_result(provider, "error", f"{provider} isolated temp directory creation failed", started, isolated_home="ephemeral")  # noqa: E701
    cleanup_err, res = False, None
    try:
        try:
            if os.name == "posix": os.chmod(tmp_root, 0o700)  # noqa: E701
        except OSError: res = _smoke_result(provider, "error", f"{provider} isolated temp directory creation failed", started, isolated_home="ephemeral")  # noqa: E701
        else: res = fn(tmp_root, started)  # noqa: E701
    finally:
        try: cleanup_ephemeral_audit_home(tmp_root)  # noqa: E701
        except OSError: cleanup_err = True  # noqa: E701
    if res is None: return _smoke_result(provider, "error", f"{provider} smoke probe failed", started, isolated_home="ephemeral")  # noqa: E701
    if cleanup_err:
        if res.get("ok"): return _smoke_result(provider, "error", f"{provider} isolated temp directory cleanup failed", started, isolated_home=str(res.get("isolated_home") or "ephemeral"))  # noqa: E701
        return {**res, "ok": False, "cleanup_failed": True, "detail": f"{res['detail']}; isolated temp directory cleanup failed"}
    return res


def _smoke_allowlisted_env(env_map: Mapping[str, str], provider: str) -> dict[str, str]:
    allowed = _SMOKE_BASE_ENV_KEYS | _SMOKE_PROVIDER_ENV_KEYS[provider]
    return {k: v for k, v in env_map.items() if k in allowed}


def _smoke_check_claude(env_map: Mapping[str, str], *, run: RunFn, timeout: float) -> dict[str, Any]:
    def _body(tmp_root: Path, started: float) -> dict[str, Any]:
        try: child_env, _ = isolated_claude_cli_env(tmp_root, _smoke_allowlisted_env(env_map, "claude"))  # noqa: E701
        except (ValueError, OSError): return _smoke_result("claude", "error", "claude isolated environment setup failed", started, isolated_home="ephemeral")  # noqa: E701
        home_mode = "ephemeral" if os.path.realpath(child_env.get("HOME", "")) == os.path.realpath(str(tmp_root.resolve() / "home")) else "macos_keychain_fallback"
        proc, err_res = _exec_smoke_cmd("claude", _CLAUDE_SMOKE_ARGV, run=run, timeout=timeout, env=child_env, cwd=child_env["TMPDIR"], started=started, isolated_home=home_mode, timeout_label=timeout)
        if err_res is not None or proc is None: return err_res or _smoke_result("claude", "error", "claude smoke probe failed", started, isolated_home=home_mode)  # noqa: E701
        probe_status, reason, detail = evaluate_json_probe(_CLAUDE_SMOKE_PROBE_CFG, proc.stdout or "", returncode=proc.returncode)
        if probe_status == STATUS_PASS: return _smoke_result("claude", "ok", "claude isolated smoke probe succeeded", started, isolated_home=home_mode, exit_code=0)  # noqa: E701
        if detail.get("auth_error_detected") or _is_auth_error_text(f"{proc.stdout or ''}\n{proc.stderr or ''}"):
            return _smoke_result("claude", "auth_error", f"claude authentication or keychain failure (exit {proc.returncode})", started, isolated_home=home_mode, exit_code=proc.returncode)
        return _smoke_result("claude", "error", f"claude smoke probe failed: {reason}", started, isolated_home=home_mode, exit_code=proc.returncode)

    return _run_with_smoke_tmp("claude", _body)


def _smoke_check_codex(env_map: Mapping[str, str], *, run: RunFn, timeout: float, source_home: Path | None) -> dict[str, Any]:
    def _body(tmp_root: Path, started: float) -> dict[str, Any]:
        deadline = started + timeout
        try: isolated_env = prepare_ephemeral_audit_home(tmp_root, provider="codex", source_home=source_home)  # noqa: E701
        except (ValueError, OSError): return _smoke_result("codex", "error", "codex isolated environment setup failed", started, isolated_home="ephemeral")  # noqa: E701
        child_env = {**_smoke_allowlisted_env(env_map, "codex"), **isolated_env}
        cwd, ver_timeout = child_env["TMPDIR"], min(10.0, timeout)
        ver_proc, err_res = _exec_smoke_cmd("codex", ["codex", "--version"], run=run, timeout=ver_timeout, env=child_env, cwd=cwd, started=started, isolated_home="ephemeral", timeout_label=ver_timeout)
        if err_res is not None or ver_proc is None: return err_res or _smoke_result("codex", "error", "codex --version failed", started, isolated_home="ephemeral")  # noqa: E701
        if ver_proc.returncode != 0:
            if _is_auth_error_text(f"{ver_proc.stdout or ''}\n{ver_proc.stderr or ''}"): return _smoke_result("codex", "auth_error", f"codex authentication failure (exit {ver_proc.returncode})", started, isolated_home="ephemeral", exit_code=ver_proc.returncode)  # noqa: E701
            return _smoke_result("codex", "error", f"codex --version failed (exit {ver_proc.returncode})", started, isolated_home="ephemeral", exit_code=ver_proc.returncode)
        cli_version = m.group(1) if (m := _CLI_VERSION_RE.search(ver_proc.stdout or "")) else None
        if (rem := deadline - time.monotonic()) <= 0: return _smoke_result("codex", "timeout", f"codex smoke probe timed out after {timeout:g}s", started, isolated_home="ephemeral", version=cli_version)  # noqa: E701
        proc, err_res = _exec_smoke_cmd("codex", _CODEX_SMOKE_ARGV, run=run, timeout=rem, env=child_env, cwd=cwd, started=started, isolated_home="ephemeral", timeout_label=timeout, version=cli_version)
        if err_res is not None or proc is None: return err_res or _smoke_result("codex", "error", "codex smoke probe failed", started, isolated_home="ephemeral", version=cli_version)  # noqa: E701
        if proc.returncode == 0 and _codex_stdout_is_ok(proc.stdout or ""): return _smoke_result("codex", "ok", f"codex isolated smoke probe succeeded{f' (v{cli_version})' if cli_version else ''}", started, isolated_home="ephemeral", exit_code=0, version=cli_version)  # noqa: E701
        if _is_auth_error_text(f"{proc.stdout or ''}\n{proc.stderr or ''}"): return _smoke_result("codex", "auth_error", f"codex authentication failure (exit {proc.returncode})", started, isolated_home="ephemeral", exit_code=proc.returncode, version=cli_version)  # noqa: E701
        return _smoke_result("codex", "error", "codex smoke probe response did not match expected sentinel" if proc.returncode == 0 else f"codex smoke probe failed (exit {proc.returncode})", started, isolated_home="ephemeral", exit_code=proc.returncode, version=cli_version)

    return _run_with_smoke_tmp("codex", _body)


def _read_private_text(path: Path, label: str, *, optional: bool = False) -> tuple[str | None, str | None]:
    try: raw_st = _lstat(path)  # noqa: E701
    except RunnerError: return None, f"{label} cannot be inspected"  # noqa: E701
    if raw_st is None: return ("", None) if optional else (None, f"{label} is missing")  # noqa: E701
    euid = (os.geteuid() if hasattr(os, "geteuid") else os.getuid()) if os.name == "posix" else 0
    if not _lstat(path, "reg") or (os.name == "posix" and (raw_st.st_uid != euid or (raw_st.st_mode & 0o022))): return None, f"{label} is not a private regular file"  # noqa: E701
    try: return path.read_text(encoding="utf-8"), None  # noqa: E701
    except (OSError, UnicodeDecodeError): return None, f"{label} is unreadable"  # noqa: E701


def _read_private_env_file(env_path: Path, label: str, *, optional: bool = False) -> tuple[dict[str, str] | None, str | None]:
    text, err = _read_private_text(env_path, label, optional=optional)
    if err or text is None: return None, err  # noqa: E701
    parsed: dict[str, str] = {}
    for ln in (x.strip() for x in text.splitlines()):
        if not ln or ln.startswith("#") or "=" not in ln: continue  # noqa: E701
        k, v = (p.strip() for p in ln.split("=", 1))
        if k: parsed[k] = v[1:-1] if (len(v) >= 2 and v[0] == v[-1] and v[0] in {'"', "'"}) else v  # noqa: E701
    return parsed, None


def _load_systemd_service_env(unit_path: Path, runner_name: str) -> tuple[dict[str, str] | None, str | None]:
    dropin_dir = Path(f"{unit_path}.d")
    try:
        if dropin_dir.is_dir() and any(dropin_dir.glob("*.conf")): return None, f"runner {runner_name} systemd drop-in overrides (.d/*.conf) are unsupported"  # noqa: E701
        if not stat.S_ISREG(os.stat(unit_path).st_mode): return None, f"runner {runner_name} systemd unit is not a regular file"  # noqa: E701
        text = unit_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError): return None, f"runner {runner_name} systemd unit is unreadable"  # noqa: E701
    env_inline: dict[str, str] = {}
    env_files: list[tuple[Path, bool]] = []
    in_service = False
    for ln in (raw_ln.strip() for raw_ln in text.splitlines()):
        if not ln or ln.startswith(("#", ";")): continue  # noqa: E701
        if ln.startswith("[") and ln.endswith("]"): in_service = ln == "[Service]"; continue  # noqa: E701, E702
        if not in_service or "=" not in ln: continue  # noqa: E701
        k, v = (p.strip() for p in ln.split("=", 1))
        if k in {"PassEnvironment", "UnsetEnvironment"}: return None, f"runner {runner_name} systemd directive {k}= is unsupported"  # noqa: E701
        if k == "Environment":
            if not v: env_inline.clear(); continue  # noqa: E701, E702
            try: toks = shlex.split(v)  # noqa: E701
            except ValueError: return None, f"runner {runner_name} systemd unit has malformed Environment="  # noqa: E701
            for tok in toks:
                if "%" in tok: return None, f"runner {runner_name} systemd Environment= specifiers (%) are unsupported"  # noqa: E701
                if "=" in tok and (ek := tok.split("=", 1)[0]): env_inline[ek] = tok.split("=", 1)[1]  # noqa: E701
        elif k == "EnvironmentFile":
            if not v: env_files.clear(); continue  # noqa: E701, E702
            opt, raw_f = v.startswith("-"), (v[1:].strip() if v.startswith("-") else v)
            raw_f = raw_f[1:-1] if (len(raw_f) >= 2 and raw_f[0] == raw_f[-1] and raw_f[0] in {'"', "'"}) else raw_f
            if not raw_f or not os.path.isabs(raw_f) or any(c in raw_f for c in ("*", "?", "[", "%")): return None, f"runner {runner_name} systemd EnvironmentFile must be a literal absolute path"  # noqa: E701
            env_files.append((Path(raw_f), opt))
    # Per systemd.exec(5), Environment= is applied first, then EnvironmentFile= overrides it.
    env_out = dict(env_inline)
    for ef_path, opt in env_files:
        ef_vals, ef_err = _read_private_env_file(ef_path, f"runner {runner_name} EnvironmentFile", optional=opt)
        if ef_err or ef_vals is None: return None, ef_err  # noqa: E701
        env_out.update(ef_vals)
    return env_out, None


def _validate_smoke_path(raw_path: str, *, blocked_roots: Sequence[Path]) -> str | None:
    safe: str | None = raw_path
    for root in blocked_roots:
        safe = _normalize_sync_env_value("PATH", safe, runners_root_real=root)
        if safe is None:
            return None
    return safe


def _load_runner_service_env(runner: Mapping[str, Any], *, base_home: Path | None, runners_dir: Path | None = None) -> tuple[dict[str, str] | None, str | None]:
    svc: dict[str, str] = {**({"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"} if os.name == "posix" else {}), **({"HOME": str(base_home)} if base_home is not None else {})}
    r_name = str(runner.get("name") or Path(str(runner.get("directory") or "")).name)
    if isinstance(plist_path := runner.get("plist_path"), str) and plist_path and (loaded := _load_plist(Path(plist_path))) and isinstance(pl_env := loaded[1].get("EnvironmentVariables"), dict):
        svc.update({k: v for k, v in pl_env.items() if isinstance(k, str) and isinstance(v, str)})
    if isinstance(unit_path := runner.get("unit_path"), str) and unit_path:
        sd_env, sd_err = _load_systemd_service_env(Path(unit_path), r_name)
        if sd_err or sd_env is None: return None, sd_err  # noqa: E701
        svc.update(sd_env)
    blocked_roots: list[Path] = []
    if (r_root := runners_dir if runners_dir is not None else (base_home / DEFAULT_RUNNERS_DIR if base_home is not None else None)) is not None:
        blocked_roots.append(Path(os.path.realpath(str(r_root))))
    if isinstance(r_dir := runner.get("directory"), str) and r_dir:
        blocked_roots.append(Path(os.path.realpath(r_dir)))
        dp_text, dp_err = _read_private_text(Path(r_dir) / ".path", f"runner {r_name} .path", optional=True)
        if dp_err or dp_text is None: return None, dp_err  # noqa: E701
        dp_val = dp_text.strip()
        if any(c in dp_val for c in ("\x00", "\r", "\n")): return None, f"runner {r_name} .path is malformed"  # noqa: E701
        if dp_val: svc["PATH"] = dp_val  # noqa: E701
        dot_env, dot_err = _read_private_env_file(Path(r_dir) / ".env", f"runner {r_name} .env", optional=True)
        if dot_err or dot_env is None: return None, dot_err  # noqa: E701
        svc.update(dot_env)
    if os.name == "posix" and "PATH" in svc:
        safe_path = _validate_smoke_path(svc["PATH"], blocked_roots=blocked_roots or [Path("/nonexistent-code-mower-root")])
        if safe_path is None: return None, f"runner {r_name} has unsafe PATH"  # noqa: E701
        svc["PATH"] = safe_path
    return svc, None


def _validate_remote_smoke_payload(payload: dict[str, Any], expected_providers: Sequence[str], host: str) -> dict[str, Any]:
    if payload.get("action") != "smoke" or not isinstance(payload.get("ok"), bool):
        raise RunnerError(f"remote smoke response from {host} has unexpected action or ok status")
    if payload.get("ok") is False and payload.get("status") == "error" and isinstance(payload.get("error"), str) and payload["error"]:
        return payload
    checks, summary, issues = payload.get("checks"), payload.get("summary"), payload.get("venv_issues")
    if not isinstance(checks, list) or (summary is not None and not isinstance(summary, Mapping)) or (issues is not None and (not isinstance(issues, list) or any(not isinstance(i, str) for i in issues))):
        raise RunnerError(f"remote smoke response from {host} is malformed")
    seen_providers: set[str] = set()
    for item in checks:
        if not isinstance(item, Mapping) or not isinstance(p := item.get("provider"), str) or not isinstance(item.get("status"), str) or not isinstance(item.get("ok"), bool):
            raise RunnerError(f"remote smoke response from {host} has malformed check entries")
        seen_providers.add(p)
    if payload.get("ok") is True and (
        payload.get("status") != "ok"
        or payload.get("error")
        or seen_providers != set(expected_providers)
        or any(c["ok"] is not True or c["status"] != "ok" for c in checks)
        or (summary is not None and (summary.get("total") != len(checks) or summary.get("passed") != len(checks) or summary.get("failed") != 0))
    ):
        raise RunnerError(f"remote smoke response from {host} reported ok with incomplete or contradictory results ({', '.join(expected_providers)})")
    return payload


def run_runners_smoke(*, host: str | None = None, runners_dir: str | Path | None = None, venv_path: str | Path | None = None, providers: str | Sequence[str] | None = None, timeout: float = DEFAULT_SMOKE_TIMEOUT, home: Path | None = None, systemd_dir: Path | None = None, run: RunFn | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    valid_providers, valid_timeout, runner = validate_smoke_providers(providers), validate_smoke_timeout(timeout), (subprocess.run if run is None else run)
    if host is not None:
        ssh_timeout = max(90.0, SSH_TIMEOUT + VERIFY_TIMEOUT + len(valid_providers) * valid_timeout + 30.0)
        payload = _run_ssh_json(host, ["code-mower", "runners", "smoke", "--json", "--providers", ",".join(valid_providers), "--timeout", f"{valid_timeout:g}"], run=runner, extras={"--runners-dir": runners_dir, "--venv-path": venv_path}, timeout=ssh_timeout)
        return _validate_remote_smoke_payload(payload, valid_providers, payload["host"])
    env_map, base_home = (os.environ if env is None else env), _resolve_home(home, env)
    exp_runners_dir = _expand_path(runners_dir, home=base_home) if runners_dir is not None else None
    runners, _, plist_errors = _discover_local_runners(home=base_home, runners_dir=exp_runners_dir, systemd_dir=systemd_dir)
    unit_errors: list[str] = []
    user_sd = systemd_dir if systemd_dir is not None else (base_home / ".config/systemd/user" if base_home is not None else None)
    cur_uid = os.geteuid() if hasattr(os, "geteuid") else None
    allowed_sd_users = {u for u in (_current_username(), str(cur_uid) if cur_uid is not None else "") if u}
    for sd_dir in dict.fromkeys(d for d in (user_sd, SYSTEM_SYSTEMD_DIR) if d is not None):
        if not sd_dir.is_dir(): continue  # noqa: E701
        for unit in sorted(sd_dir.glob("actions.runner.*.service")):
            try:
                if not stat.S_ISREG(os.stat(unit).st_mode): unit_errors.append(f"unreadable systemd unit ({unit}): not a regular file"); continue  # noqa: E701, E702
                u_text = unit.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc: unit_errors.append(f"unreadable systemd unit ({unit}): {exc}"); continue  # noqa: E701, E702
            u_wd, u_user = _parse_systemd_service(u_text)
            if sd_dir == SYSTEM_SYSTEMD_DIR and cur_uid != 0 and (u_user if u_user is not None else "root") not in allowed_sd_users: continue  # noqa: E701
            if u_wd and ("%" in u_wd or not os.path.isabs(u_wd)): unit_errors.append(f"unsupported systemd WorkingDirectory in {unit}")  # noqa: E701
    discovery_errors = [*plist_errors, *unit_errors]
    cm_runners = [r for r in runners if _is_code_mower_runner(r, home=base_home, runners_dir=exp_runners_dir) and (r.get("configured") or r.get("service_type") != "directory")]
    safe_runners: list[tuple[Mapping[str, Any], dict[str, str], str]] = []
    bad_runner_envs: list[tuple[str, str]] = []
    for r in cm_runners:
        r_name = str(r.get("name") or Path(str(r.get("directory") or "")).name)
        svc_env, svc_err = _load_runner_service_env(r, base_home=base_home, runners_dir=exp_runners_dir)
        bad_runner_envs.append((r_name, svc_err or f"runner {r_name} .env error")) if (svc_err or svc_env is None) else safe_runners.append((r, svc_env, r_name))
    venv_issues, resolved_venv_str, venv_ok, venv_version = [*discovery_errors, *(err for _, err in bad_runner_envs)], None, False, None
    try:
        resolved_venv, conflicting_venvs, invalid_py = _resolve_discovered_venv([r for r, _, _ in safe_runners], venv_path=venv_path, env_map=env_map, base_home=base_home, runners_dir=exp_runners_dir)
        resolved_venv_str = str(resolved_venv)
        venv_issues.extend([*invalid_py, *([f"multiple conflicting runner venv paths discovered ({', '.join(conflicting_venvs)})"] if conflicting_venvs else [])])
        venv_ok, resolved_py, venv_err = _validate_venv_dir(resolved_venv)
        if not venv_ok: venv_issues.append(venv_err or f"shared runner venv missing: {resolved_venv}")  # noqa: E701
        elif resolved_py is not None:
            venv_version = _probe_python_version(resolved_py, run=runner, env=env_map, timeout=min(VERIFY_TIMEOUT, valid_timeout))
            if venv_version is None: venv_issues.append(f"code-mower not installed in runner venv: {resolved_venv}")  # noqa: E701
    except RunnerError as exc:
        if venv_path is not None: raise  # noqa: E701
        venv_issues.append(str(exc))
    checks: list[dict[str, Any]] = []
    if discovery_errors:
        env_source = "runner_env"
        checks = [_smoke_result(p, "error", f"runner service discovery failed ({len(discovery_errors)} unreadable/malformed unit or plist(s))", time.monotonic(), isolated_home="runner_env") for p in valid_providers]
    elif cm_runners:
        env_source, req_smoke_keys = "runner_env", _SMOKE_BASE_ENV_KEYS | {k for p in valid_providers for k in _SMOKE_PROVIDER_ENV_KEYS[p]}
        grouped: dict[tuple[tuple[str, str], ...], tuple[dict[str, str], list[str]]] = {}
        for r_name, svc_err in bad_runner_envs:
            checks.extend({**_smoke_result(p, "error", svc_err, time.monotonic(), isolated_home="runner_env"), "runners": [r_name]} for p in valid_providers)
        for _, svc_env, r_name in safe_runners:
            grouped.setdefault(tuple(sorted((k, v) for k, v in svc_env.items() if k in req_smoke_keys)), (svc_env, []))[1].append(r_name)
        if len(grouped) > 1:
            all_names = [n for _, names in grouped.values() for n in names]
            checks.extend({**_smoke_result(p, "error", f"multiple conflicting runner service environments discovered ({', '.join(all_names)}); align runner .env files", time.monotonic(), isolated_home="runner_env"), "runners": all_names} for p in valid_providers)
        elif len(grouped) == 1:
            svc_env, r_names = next(iter(grouped.values()))
            codex_src = Path(raw_h) if (raw_h := svc_env.get("HOME", "").strip()) else base_home
            checks.extend({**(_smoke_check_claude(svc_env, run=runner, timeout=valid_timeout) if p == "claude" else _smoke_check_codex(svc_env, run=runner, timeout=valid_timeout, source_home=codex_src)), "runners": r_names} for p in valid_providers)
    else:
        env_source, probe_env = "ambient", dict(env_map)
        if base_home is not None and (home is not None or not probe_env.get("HOME", "").strip()): probe_env["HOME"] = str(base_home)  # noqa: E701
        codex_src = Path(raw_h) if (raw_h := probe_env.get("HOME", "").strip()) else base_home
        checks = [_smoke_check_claude(probe_env, run=runner, timeout=valid_timeout) if p == "claude" else _smoke_check_codex(probe_env, run=runner, timeout=valid_timeout, source_home=codex_src) for p in valid_providers]
    passed, by_status = sum(1 for c in checks if c["ok"]), {}
    for c in checks: by_status[c["status"]] = by_status.get(c["status"], 0) + 1  # noqa: E701
    all_ok = bool(checks) and passed == len(checks)
    return {"schema_version": SCHEMA_VERSION, "action": "smoke", "ok": all_ok, "status": "ok" if all_ok else "failed", "host": "local", "env_source": env_source, "venv_path": resolved_venv_str, "venv_exists": venv_ok, "venv_version": venv_version, "runner_count": len(runners), "providers": valid_providers, "checks": checks, "summary": {"total": len(checks), "passed": passed, "failed": len(checks) - passed, "by_status": by_status}, **({"venv_issues": venv_issues} if venv_issues else {})}


def _sanitize_expires_at(raw: str | None) -> str | None:
    if not isinstance(raw, str): return None  # noqa: E701
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}: val = val[1:-1].strip()  # noqa: E701
    return val if (val and len(val) <= 40 and _EXPIRES_AT_RE.fullmatch(val)) else None


def _env_stat_sig(st: os.stat_result | None) -> tuple[int, int, int, int, int] | None:
    return None if st is None else (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _open_safe_dir(path: Path, label: str, *, parent_fd: int | None = None, entry_name: str | None = None) -> int:
    target: Path | str = entry_name if (parent_fd is not None and entry_name is not None) else path
    try: st = os.lstat(target, dir_fd=parent_fd) if parent_fd is not None else _lstat(path)  # noqa: E701
    except FileNotFoundError: st = None  # noqa: E701
    except OSError as exc: raise RunnerError(f"cannot inspect {label} {path}: {exc.strerror or exc}") from exc  # noqa: E701
    if st is None: raise RunnerError(f"{label} not found: {path}")  # noqa: E701
    if stat.S_ISLNK(st.st_mode): raise RunnerError(f"refusing to use symlinked {label}: {path}")  # noqa: E701
    if not stat.S_ISDIR(st.st_mode): raise RunnerError(f"{label} is not a directory: {path}")  # noqa: E701
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try: dir_fd = os.open(target, flags, dir_fd=parent_fd) if parent_fd is not None else os.open(path, flags)  # noqa: E701
    except OSError as exc:
        if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}: raise RunnerError(f"refusing to use symlinked {label}: {path}") from exc  # noqa: E701
        raise RunnerError(f"cannot open {label} {path}: {exc.strerror or exc}") from exc
    try:
        dst, euid = os.fstat(dir_fd), (os.geteuid() if hasattr(os, "geteuid") else os.getuid())
        if not stat.S_ISDIR(dst.st_mode): raise RunnerError(f"{label} is not a directory: {path}")  # noqa: E701
        if dst.st_uid != euid or (dst.st_mode & 0o022) != 0: raise RunnerError(f"{label} {path} has unsafe ownership or group/world-writable permissions")  # noqa: E701
        return dir_fd
    except BaseException:
        with suppress(OSError): os.close(dir_fd)  # noqa: E701
        raise


def _lstat_reg_at(path: Path, name: str, *, dir_fd: int | None = None) -> os.stat_result | None:
    try: st = os.lstat(name, dir_fd=dir_fd) if dir_fd is not None else _lstat(path / name)  # noqa: E701
    except FileNotFoundError: return None  # noqa: E701
    except OSError as exc: raise RunnerError(f"cannot inspect path {path / name}: {exc.strerror or exc}") from exc  # noqa: E701
    return st if (st is not None and not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode)) else None


def _read_regular_env_bytes(path: Path, label: str, *, mode_policy: str, dir_fd: int | None = None) -> tuple[bytes, int | None, tuple[int, int, int, int, int]]:
    target: Path | str = path.name if dir_fd is not None else path
    try: st = os.lstat(target, dir_fd=dir_fd) if dir_fd is not None else _lstat(path)  # noqa: E701
    except FileNotFoundError: st = None  # noqa: E701
    except OSError as exc: raise RunnerError(f"cannot inspect {label} {path}: {exc.strerror or exc}") from exc  # noqa: E701
    if st is None: raise RunnerError(f"{label} not found: {path}")  # noqa: E701
    if stat.S_ISLNK(st.st_mode): raise RunnerError(f"refusing to read symlinked {label}: {path}")  # noqa: E701
    if not stat.S_ISREG(st.st_mode): raise RunnerError(f"{label} is not a regular file: {path}")  # noqa: E701
    o_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try: fd = os.open(target, o_flags, dir_fd=dir_fd) if dir_fd is not None else os.open(path, o_flags)  # noqa: E701
    except OSError as exc:
        if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}: raise RunnerError(f"refusing to read symlinked {label}: {path}") from exc  # noqa: E701
        if exc.errno == errno.ENOENT: raise RunnerError(f"{label} not found: {path}") from exc  # noqa: E701
        raise RunnerError(f"cannot open {label} {path}: {exc.strerror or exc}") from exc
    mode: int | None = None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode): raise RunnerError(f"{label} is not a regular file: {path}")  # noqa: E701
        if fst.st_size > MAX_ENV_FILE_BYTES: raise RunnerError(f"{label} {path} exceeds maximum size ({MAX_ENV_FILE_BYTES} bytes)")  # noqa: E701
        if os.name == "posix":
            euid, mode = (os.geteuid() if hasattr(os, "geteuid") else os.getuid()), stat.S_IMODE(fst.st_mode)
            if fst.st_uid != euid: raise RunnerError(f"{label} {path} is not owned by current user")  # noqa: E701
            if mode_policy == "0600" and ((mode & 0o077) != 0 or mode not in {0o600, 0o400}): raise RunnerError(f"{label} {path} has unsafe permissions {mode:04o} (expected 0600); run: chmod 600 {shlex.quote(str(path))}")  # noqa: E701
            if mode_policy == "private" and (mode & 0o022) != 0: raise RunnerError(f"{label} {path} has group/world-writable permissions {mode:04o}")  # noqa: E701
        sig = (fst.st_dev, fst.st_ino, fst.st_size, fst.st_mtime_ns, fst.st_ctime_ns)
        with os.fdopen(fd, "rb") as fh:
            fd = -1; raw = fh.read(MAX_ENV_FILE_BYTES + 1)  # noqa: E702
    except OSError as exc: raise RunnerError(f"cannot read {label} {path}: {exc.strerror or exc}") from exc  # noqa: E701
    finally:
        if fd >= 0:
            with suppress(OSError): os.close(fd)  # noqa: E701
    if len(raw) > MAX_ENV_FILE_BYTES: raise RunnerError(f"{label} {path} exceeds maximum size ({MAX_ENV_FILE_BYTES} bytes)")  # noqa: E701
    return raw, mode, sig


def _decode_env_text(raw: bytes, label: str) -> str:
    if b"\x00" in raw or b"\r" in raw: raise RunnerError(f"{label}: contains forbidden NUL or CR character")  # noqa: E701
    try: return raw.decode("utf-8")  # noqa: E701
    except UnicodeDecodeError as exc: raise RunnerError(f"{label}: is not valid UTF-8") from exc  # noqa: E701


def _read_expires_at_from_env_file(path: Path, *, mode_policy: str) -> str | None:
    try: text = _decode_env_text(_read_regular_env_bytes(path, "env file", mode_policy=mode_policy)[0], "env file")  # noqa: E701
    except RunnerError: return None  # noqa: E701
    found: str | None = None
    for line in text.split("\n"):
        if (s := line.strip()) and not s.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if k.strip() == CLAUDE_OAUTH_EXPIRES_AT_KEY: found = v  # noqa: E701
    return _sanitize_expires_at(found)


def _extract_claude_oauth_expires_at(base_home: Path | None, cm_runners: Sequence[Mapping[str, Any]]) -> str | None:
    if base_home is not None and (exp := _read_expires_at_from_env_file(base_home / DEFAULT_SHARED_ENV_REL, mode_policy="0600")) is not None: return exp  # noqa: E701
    for r in cm_runners:
        if not r.get("env_read_error") and isinstance(r_dir := r.get("directory"), str) and r_dir:
            if (exp := _read_expires_at_from_env_file(Path(r_dir) / ".env", mode_policy="private")) is not None: return exp  # noqa: E701
    return None


def _parse_strict_shared_env(raw: bytes, label: str) -> dict[str, str]:
    text, parsed = _decode_env_text(raw, label), {}
    for lineno, line in enumerate(text.split("\n"), start=1):
        if any(c in _UNICODE_LINE_SEPS for c in line): raise RunnerError(f"{label}:{lineno}: contains forbidden multiline separator")  # noqa: E701
        if not (s := line.strip()) or s.startswith("#"): continue  # noqa: E701
        if "=" not in line: raise RunnerError(f"{label}:{lineno}: malformed line (missing '=')")  # noqa: E701
        key, raw_val = line.split("=", 1)
        if not _STRICT_ENV_KEY_RE.fullmatch(key): raise RunnerError(f"{label}:{lineno}: invalid env key (must match ^[A-Z_][A-Z0-9_]*$)")  # noqa: E701
        if key in parsed: raise RunnerError(f"{label}:{lineno}: duplicate env key {key}")  # noqa: E701
        if any(ord(c) < 32 or ord(c) == 127 for c in raw_val): raise RunnerError(f"{label}:{lineno}: forbidden control character in value for {key}")  # noqa: E701
        if raw_val.startswith(('"', "'")):
            q = raw_val[0]
            if len(raw_val) < 2 or raw_val[-1] != q or q in raw_val[1:-1] or (q == '"' and "\\" in raw_val[1:-1]):
                raise RunnerError(f"{label}:{lineno}: malformed or unbalanced quotes in value for {key}")
            val = raw_val[1:-1]
        elif raw_val.endswith(('"', "'")): raise RunnerError(f"{label}:{lineno}: unbalanced trailing quote in value for {key}")  # noqa: E701
        else: val = raw_val  # noqa: E701
        parsed[key] = val
    if not parsed: raise RunnerError(f"{label}: shared env source contains no entries")  # noqa: E701
    return parsed


@contextmanager
def _runner_env_lock(r_dir: Path, *, dir_fd: int | None = None) -> Iterator[None]:
    lock_name = ".env.code-mower-sync.lock"
    if os.name == "nt":
        try:
            with file_locks.exclusive_file_lock(r_dir / lock_name, timeout_seconds=10.0): yield  # noqa: E701
        except (file_locks.FileLockError, OSError) as exc: raise RunnerError(f"unable to lock runner env in {r_dir}: {exc}") from exc  # noqa: E701
        return
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try: fd = os.open(lock_name, flags, 0o600, dir_fd=dir_fd) if dir_fd is not None else os.open(r_dir / lock_name, flags, 0o600)  # noqa: E701
    except OSError as exc: raise RunnerError(f"unable to lock runner env in {r_dir}: {exc.strerror or exc}") from exc  # noqa: E701
    try:
        with os.fdopen(fd, "r+", encoding="utf-8") as handle:
            fd = -1
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode): raise RunnerError(f"runner env lock path is not a regular file: {r_dir / lock_name}")  # noqa: E701
            os.fchmod(handle.fileno(), 0o600)
            with file_locks.exclusive_handle_lock(handle, timeout_seconds=10.0): yield  # noqa: E701
    except (file_locks.FileLockError, OSError) as exc: raise RunnerError(f"unable to lock runner env in {r_dir}: {exc}") from exc  # noqa: E701
    finally:
        if fd >= 0:
            with suppress(OSError): os.close(fd)  # noqa: E701


def _atomic_write_secret_env(path: Path, data: bytes, *, expected_sig: tuple[int, int, int, int, int] | None, dir_fd: int | None = None) -> None:
    own_dir_fd = False
    if dir_fd is None:
        if os.name == "posix":
            dir_fd, own_dir_fd = _open_safe_dir(path.parent, "runner directory"), True
        elif (p_st := _lstat(path.parent)) is None or stat.S_ISLNK(p_st.st_mode) or not stat.S_ISDIR(p_st.st_mode):
            raise RunnerError(f"refusing to write runner .env into non-directory or symlinked parent: {path.parent}")
    flags, fd, tmp_name = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), None, None
    try:
        with _runner_env_lock(path.parent, dir_fd=dir_fd):
            for _ in range(8):
                cand_name = f".{path.name}.tmp.{secrets.token_hex(8)}"
                try: fd, tmp_name = (os.open(cand_name, flags, 0o600, dir_fd=dir_fd) if dir_fd is not None else os.open(path.parent / cand_name, flags, 0o600)), cand_name; break  # noqa: E701, E702
                except FileExistsError: continue  # noqa: E701
            if fd is None or tmp_name is None: raise RunnerError(f"failed to allocate temporary file for {path}")  # noqa: E701
            if os.name == "posix": os.fchmod(fd, 0o600)  # noqa: E701
            with os.fdopen(fd, "wb") as fh:
                fd = None; fh.write(data); fh.flush(); os.fsync(fh.fileno())  # noqa: E702
            try: now_st = os.lstat(path.name, dir_fd=dir_fd) if dir_fd is not None else _lstat(path)  # noqa: E701
            except FileNotFoundError: now_st = None  # noqa: E701
            if now_st is not None and (stat.S_ISLNK(now_st.st_mode) or not stat.S_ISREG(now_st.st_mode)): raise RunnerError(f"refusing to overwrite non-regular or symlinked runner .env: {path}")  # noqa: E701
            if _env_stat_sig(now_st) != expected_sig: raise RunnerError(f"concurrent modification detected for {path}; re-run sync-env")  # noqa: E701
            if dir_fd is not None: os.replace(tmp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)  # noqa: E701
            else: os.replace(path.parent / tmp_name, path)  # noqa: E701
            tmp_name = None
            if dir_fd is not None:
                with suppress(OSError): os.fsync(dir_fd)  # noqa: E701
                fst = os.lstat(path.name, dir_fd=dir_fd)
                if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode) or stat.S_IMODE(fst.st_mode) != 0o600: raise RunnerError(f"post-write permission verification failed for {path} (expected regular file mode 0600)")  # noqa: E701
    except (RunnerError, OSError) as exc:
        if fd is not None:
            with suppress(OSError): os.close(fd)  # noqa: E701
        if tmp_name is not None:
            with suppress(OSError): os.unlink(tmp_name, dir_fd=dir_fd) if dir_fd is not None else os.unlink(path.parent / tmp_name)  # noqa: E701
        if isinstance(exc, RunnerError): raise  # noqa: E701
        raise RunnerError(f"failed to write {path}: {exc.strerror or exc}") from exc
    finally:
        if own_dir_fd and dir_fd is not None:
            with suppress(OSError): os.close(dir_fd)  # noqa: E701


def _plan_runner_env_sync(r_name: str, r_dir: Path, shared_env: Mapping[str, str], *, dir_fd: int | None = None) -> tuple[dict[str, Any], bytes, tuple[int, int, int, int, int] | None]:
    own_dir_fd = False
    if dir_fd is None:
        if os.name == "posix": dir_fd, own_dir_fd = _open_safe_dir(r_dir, "runner directory"), True  # noqa: E701
        elif (r_st := _lstat(r_dir)) is None or stat.S_ISLNK(r_st.st_mode) or not stat.S_ISDIR(r_st.st_mode):
            raise RunnerError(f"refusing to sync into missing, non-directory, or symlinked runner directory: {r_dir}")
    env_path, existing_lines, existing_mode, env_sig = r_dir / ".env", [], None, None
    try:
        try: has_env = (os.lstat(".env", dir_fd=dir_fd) if dir_fd is not None else _lstat(env_path)) is not None  # noqa: E701
        except FileNotFoundError: has_env = False  # noqa: E701
        except OSError as exc: raise RunnerError(f"cannot inspect runner {r_name} .env: {exc.strerror or exc}") from exc  # noqa: E701
        if has_env:
            raw, existing_mode, env_sig = _read_regular_env_bytes(env_path, f"runner {r_name} .env", mode_policy="private", dir_fd=dir_fd)
            text = _decode_env_text(raw, f"runner {r_name} .env ({env_path})")
            existing_lines = text.split("\n")
            if text.endswith("\n") and existing_lines and existing_lines[-1] == "": existing_lines.pop()  # noqa: E701
    finally:
        if own_dir_fd and dir_fd is not None:
            with suppress(OSError): os.close(dir_fd)  # noqa: E701
    preserved_lines, preserved_keys, existing_shared, shared_counts = [], set(), {}, {}
    for lineno, line in enumerate(existing_lines, start=1):
        if any(c in _UNICODE_LINE_SEPS for c in line): raise RunnerError(f"runner {r_name} .env:{lineno}: contains forbidden multiline separator")  # noqa: E701
        if not (s := line.strip()) or s.startswith("#"): preserved_lines.append(line); continue  # noqa: E701, E702
        if "=" not in line: raise RunnerError(f"runner {r_name} .env:{lineno}: malformed line (missing '=')")  # noqa: E701
        ek, ev = line.split("=", 1)
        if not (ek_clean := ek.strip()) or any(c.isspace() or ord(c) < 32 for c in ek_clean): raise RunnerError(f"runner {r_name} .env:{lineno}: invalid env key")  # noqa: E701
        if ek_clean in shared_env: shared_counts[ek_clean], existing_shared[ek_clean] = shared_counts.get(ek_clean, 0) + 1, ev  # noqa: E701
        else: preserved_keys.add(ek_clean); preserved_lines.append(line)  # noqa: E701, E702
    added = sorted(k for k in shared_env if k not in existing_shared)
    updated = sorted(k for k in shared_env if k in existing_shared and existing_shared[k] != shared_env[k])
    unchanged = sorted(k for k in shared_env if k in existing_shared and existing_shared[k] == shared_env[k])
    mode_fix = os.name == "posix" and existing_mode is not None and existing_mode != 0o600
    needs_update = bool(added or updated or any(c > 1 for c in shared_counts.values()) or mode_fix)
    planned_bytes = ("\n".join([*preserved_lines, *(f"{k}={shared_env[k]}" for k in sorted(shared_env))]) + "\n").encode("utf-8")
    if len(planned_bytes) > MAX_ENV_FILE_BYTES: raise RunnerError(f"merged runner {r_name} .env exceeds maximum size ({MAX_ENV_FILE_BYTES} bytes)")  # noqa: E701
    return {"name": r_name, "directory": str(r_dir), "env_path": str(env_path), "needs_update": needs_update, "updated": False, "added_keys": added, "updated_keys": updated, "unchanged_keys": unchanged, "preserved_key_count": len(preserved_keys), "mode_fixed": mode_fix}, planned_bytes, env_sig


def _valid_env_key_list(val: Any) -> bool:
    return isinstance(val, list) and all(isinstance(k, str) and bool(_STRICT_ENV_KEY_RE.fullmatch(k)) for k in val)


def _safe_runner_name(val: Any) -> bool:
    return isinstance(val, str) and bool(_NAME_RE.fullmatch(val)) and ".." not in val and not any(p.search(val) for p in SECRET_OR_DENYLIST_PATTERNS)


def _sanitize_remote_error(raw: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f\x85\u2028\u2029]+", " ", _ANSI_ESCAPE_RE.sub(" ", raw)).strip()
    if not cleaned or redact_detail(cleaned) != cleaned or _REMOTE_SECRET_TRIGGER_RE.search(cleaned) or any(p.search(cleaned) for p in SECRET_OR_DENYLIST_PATTERNS):
        return _REMOTE_REDACTED_MSG
    return cleaned[:240]


def _validate_remote_sync_env_payload(payload: dict[str, Any], *, dry_run: bool, host: str, source_label: str) -> dict[str, Any]:
    if payload.get("action") != "sync-env" or not isinstance(payload.get("ok"), bool):
        raise RunnerError(f"remote sync-env response from {host} has unexpected action or ok status")
    if payload.get("ok") is False and isinstance(err := payload.get("error"), str) and err:
        if "errors" in payload and not (isinstance(payload["errors"], list) and all(isinstance(e, str) for e in payload["errors"])):
            raise RunnerError(f"remote sync-env error response from {host} is malformed")
        return {"schema_version": SCHEMA_VERSION, "action": "sync-env", "ok": False, "status": "error", "host": host, "error": _sanitize_remote_error(err), **({"errors": [_sanitize_remote_error(e) for e in payload["errors"]]} if "errors" in payload else {})}
    r_list, upd, would, status, src_keys, src_cnt = payload.get("runners"), payload.get("updated"), payload.get("would_update"), payload.get("status"), payload.get("source_keys"), payload.get("source_key_count")
    if payload.get("ok") is not True or payload.get("dry_run") is not dry_run or payload.get("error") or ("errors" in payload and (not isinstance(payload["errors"], list) or bool(payload["errors"]))) or not (_valid_env_key_list(src_keys) and len(src_keys) > 0 and len(set(src_keys)) == len(src_keys)) or (src_cnt is not None and (isinstance(src_cnt, bool) or src_cnt != len(src_keys))) or not (isinstance(r_list, list) and isinstance(upd, list) and isinstance(would, list)) or (payload.get("runner_count") is not None and (isinstance(payload["runner_count"], bool) or payload["runner_count"] != len(r_list))):
        raise RunnerError(f"remote sync-env response from {host} is malformed or inconsistent")
    src_set, clean_runners = set(src_keys), []
    for r in r_list:
        if not isinstance(r, Mapping) or not _safe_runner_name(r.get("name")) or not (isinstance(r.get("needs_update"), bool) and isinstance(r.get("updated"), bool)):
            raise RunnerError(f"remote sync-env response from {host} is malformed or inconsistent")
        add_k, upd_k, unc_k, mode_fix = r.get("added_keys"), r.get("updated_keys"), r.get("unchanged_keys"), r.get("mode_fixed", False)
        if not (_valid_env_key_list(add_k) and _valid_env_key_list(upd_k) and _valid_env_key_list(unc_k) and isinstance(mode_fix, bool)):
            raise RunnerError(f"remote sync-env response from {host} is malformed or inconsistent")
        s_add, s_upd, s_unc = set(add_k), set(upd_k), set(unc_k)
        if len(s_add) != len(add_k) or len(s_upd) != len(upd_k) or len(s_unc) != len(unc_k) or (s_add & s_upd) or (s_add & s_unc) or (s_upd & s_unc) or (s_add | s_upd | s_unc) != src_set:
            raise RunnerError(f"remote sync-env response from {host} has inconsistent key results")
        if ((add_k or upd_k or mode_fix) and not r["needs_update"]) or (dry_run and r["updated"]) or (not dry_run and r["updated"] != r["needs_update"]):
            raise RunnerError(f"remote sync-env response from {host} has inconsistent runner update state")
        clean_runners.append({"name": r["name"], "needs_update": r["needs_update"], "updated": r["updated"], "added_keys": list(add_k), "updated_keys": list(upd_k), "unchanged_keys": list(unc_k), "mode_fixed": mode_fix})
    exp_would, exp_upd, exp_unc = ([r["name"] for r in clean_runners if r["needs_update"]] if dry_run else []), ([] if dry_run else [r["name"] for r in clean_runners if r["updated"]]), [r["name"] for r in clean_runners if not r["needs_update"]]
    exp_status = "dry_run" if dry_run else ("updated" if exp_upd else ("no_runners" if not clean_runners else "up_to_date"))
    if status != exp_status or would != exp_would or upd != exp_upd or ("unchanged" in payload and payload["unchanged"] != exp_unc):
        raise RunnerError(f"remote sync-env response from {host} is malformed or inconsistent")
    return {"schema_version": SCHEMA_VERSION, "action": "sync-env", "ok": True, "status": status, "host": host, "dry_run": dry_run, "source": source_label, "source_key_count": len(src_keys), "source_keys": list(src_keys), "runner_count": len(clean_runners), "would_update": exp_would, "updated": exp_upd, "unchanged": exp_unc, "runners": clean_runners}


def _read_runner_name_bounded(child: Path, *, dir_fd: int | None = None) -> str:
    if _lstat_reg_at(child, ".runner", dir_fd=dir_fd) is not None:
        with suppress(RunnerError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raw_meta = _read_regular_env_bytes(child / ".runner", f"runner {child.name} .runner", mode_policy="private", dir_fd=dir_fd)[0]
            if isinstance(data := json.loads(raw_meta.decode("utf-8-sig")), dict) and isinstance(nm := data.get("agentName"), str) and (nm := nm.strip()) and not any(ord(c) < 32 or ord(c) == 127 for c in nm):
                return nm
    return child.name


def run_runners_sync_env(*, host: str | None = None, source: str | Path | None = None, runners_dir: str | Path | None = None, dry_run: bool = True, home: Path | None = None, run: RunFn | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    runner = subprocess.run if run is None else run
    if host is not None:
        try:
            payload = _run_ssh_json(host, ["code-mower", "runners", "sync-env", "--dry-run" if dry_run else "--apply", "--json"], run=runner, extras={"--source": source, "--runners-dir": runners_dir}, timeout=REMOTE_STATUS_SSH_TIMEOUT)
        except RunnerError as exc:
            raise RunnerError(_sanitize_remote_error(str(exc))) from None
        return _validate_remote_sync_env_payload(payload, dry_run=dry_run, host=payload["host"], source_label=str(source) if source is not None else f"~/{DEFAULT_SHARED_ENV_REL}")
    base_home = _resolve_home(home, env)
    if source is not None: source_path = _expand_path(source, home=base_home)  # noqa: E701
    elif base_home is not None: source_path = base_home / DEFAULT_SHARED_ENV_REL  # noqa: E701
    else: raise RunnerError("unable to resolve default shared env path without HOME")  # noqa: E701
    shared_env = _parse_strict_shared_env(_read_regular_env_bytes(source_path, "shared env source", mode_policy="0600")[0], f"shared env source {source_path}")
    scan_dir = _expand_path(runners_dir, home=base_home) if runners_dir is not None else (base_home / DEFAULT_RUNNERS_DIR if base_home is not None else None)
    if scan_dir is None: raise RunnerError("unable to resolve runners directory without HOME")  # noqa: E701
    with ExitStack() as fd_stack:
        target_runners: list[tuple[str, Path, int | None]] = []
        if _lstat(scan_dir) is not None:
            root_fd: int | None = None
            if os.name == "posix":
                root_fd = _open_safe_dir(scan_dir, "runners directory"); fd_stack.callback(os.close, root_fd)  # noqa: E702
                try: child_names = sorted(os.listdir(root_fd))  # noqa: E701
                except OSError as exc: raise RunnerError(f"cannot inspect runners directory {scan_dir}: {exc}") from exc  # noqa: E701
            else:
                if (scan_st := _lstat(scan_dir)) is None or stat.S_ISLNK(scan_st.st_mode) or not stat.S_ISDIR(scan_st.st_mode): raise RunnerError(f"runners directory is not a valid directory: {scan_dir}")  # noqa: E701
                try: child_names = sorted(p.name for p in scan_dir.iterdir())  # noqa: E701
                except OSError as exc: raise RunnerError(f"cannot inspect runners directory {scan_dir}: {exc}") from exc  # noqa: E701
            for name in child_names:
                if name.startswith(".") or name == "_cache": continue  # noqa: E701
                child = scan_dir / name
                try: cst = os.lstat(name, dir_fd=root_fd) if root_fd is not None else _lstat(child)  # noqa: E701
                except FileNotFoundError: continue  # noqa: E701
                except OSError as exc: raise RunnerError(f"cannot inspect runner directory {child}: {exc.strerror or exc}") from exc  # noqa: E701
                if cst is None: continue  # noqa: E701
                if stat.S_ISLNK(cst.st_mode): raise RunnerError(f"refusing to sync into symlinked runner directory: {child}")  # noqa: E701
                if not stat.S_ISDIR(cst.st_mode): continue  # noqa: E701
                r_fd = _open_safe_dir(child, "runner directory", parent_fd=root_fd, entry_name=name) if root_fd is not None else None
                if r_fd is not None: fd_stack.callback(os.close, r_fd)  # noqa: E701
                if _lstat_reg_at(child, ".runner", dir_fd=r_fd) or _lstat_reg_at(child, ".credentials", dir_fd=r_fd):
                    target_runners.append((_read_runner_name_bounded(child, dir_fd=r_fd), child, r_fd))
        target_runners.sort(key=lambda item: (item[0], str(item[1])))
        plans = [(*_plan_runner_env_sync(r_name, r_dir, shared_env, dir_fd=r_fd), r_dir / ".env", r_fd) for r_name, r_dir, r_fd in target_runners]
        results, applied_names = [], []
        for entry, planned_bytes, env_sig, env_path, r_fd in plans:
            if not dry_run and entry["needs_update"]:
                try: _atomic_write_secret_env(env_path, planned_bytes, expected_sig=env_sig, dir_fd=r_fd)  # noqa: E701
                except RunnerError as exc:
                    if applied_names: raise RunnerError(f"{exc} (already updated: {', '.join(applied_names)})") from exc  # noqa: E701
                    raise
                entry["updated"] = True; applied_names.append(entry["name"])  # noqa: E702
            results.append(entry)
    would_update, updated, unchanged = ([r["name"] for r in results if r["needs_update"]] if dry_run else []), ([] if dry_run else [r["name"] for r in results if r["updated"]]), [r["name"] for r in results if not r["needs_update"]]
    status = "dry_run" if dry_run else ("updated" if updated else ("no_runners" if not results else "up_to_date"))
    return {"schema_version": SCHEMA_VERSION, "action": "sync-env", "ok": True, "status": status, "host": "local", "dry_run": dry_run, "source": str(source_path), "source_key_count": len(shared_env), "source_keys": sorted(shared_env), "runner_count": len(results), "would_update": would_update, "updated": updated, "unchanged": unchanged, "runners": results}


def render_runners_text(report: Mapping[str, Any]) -> str:
    if report.get("status") == "error" and report.get("error"):
        err_msg = _sanitize_remote_error(str(report["error"])) if report.get("action") == "sync-env" else report["error"]
        return f"error ({report.get('host', 'local')}): {err_msg}\n"
    action, lines = report.get("action"), [f"code-mower runners {report.get('action')} ({report.get('host', 'local')})"]
    if action == "status":
        exp_val = _sanitize_expires_at(report.get("claude_oauth_expires_at"))
        exp_line = [f"Claude OAuth expires at: {exp_val}"] if exp_val else []
        lines.extend([f"CLI version: {report['cli_version']}", f"Shared venv: {report['venv_path']} (version: {report['venv_version'] or 'missing'})", *exp_line, f"Runners discovered: {report['runner_count']}", *(f"- {r['name']} ({r.get('repo') or 'unknown-repo'}) [{r['service_type']}]{' [SessionCreate=true]' if r.get('session_create') else ''}" for r in report.get("runners", [])), *(f"warning: {i}" for i in report.get("issues", []))])
    elif action == "upgrade":
        lines.extend([f"Status: {report['status']}", f"Shared venv: {report['venv_path']}", f"Version: {report.get('before_version') or 'unknown'} -> {report.get('after_version') or report.get('target')}", *([f"Affected runners: {', '.join(report['affected_runners'])}"] if report.get("affected_runners") else []), *(["Planned commands:", *(f"  {i}. {shlex.join(c)}" for i, c in enumerate(report["commands"], start=1))] if report.get("dry_run") and report.get("commands") else []), *([f"error: {report['error']}"] if report.get("error") else [])])
    elif action == "add":
        lines.extend([f"Status: {report['status']}", f"Repo: {report['repo']}  Runner: {report['name']}", f"Directory: {report['runner_dir']}  Venv: {report['venv_path']}"])
        if report.get("synced_env_from") and report.get("synced_env_keys"):
            lines.append(f"{'Planned sync env keys' if report.get('dry_run') else 'Synced env keys'} from {report['synced_env_from']}: {', '.join(report['synced_env_keys'])}")
        if report.get("executed_steps"):
            lines.extend(["Executed:", *(f"  {i}. {s}" for i, s in enumerate(report["executed_steps"], start=1))])
        elif report.get("steps"):
            lines.extend(["Planned steps:", *(f"  {i}. {s}" for i, s in enumerate(report["steps"], start=1))])
        if report.get("manual_follow_up"):
            host_note = f" (remote host: {report['host']})" if report.get("host") and report.get("host") != "local" else ""
            lines.extend([f"Next manual steps{host_note}:", *(f"  {i}. {s}" for i, s in enumerate(report["manual_follow_up"], start=1))])
    elif action == "smoke":
        summary = report.get("summary") if isinstance(report.get("summary"), Mapping) else {}
        chk_list = report.get("checks") if isinstance(report.get("checks"), list) else []
        iss_list = report.get("venv_issues") if isinstance(report.get("venv_issues"), list) else []
        lines.extend([
            f"Status: {'ok' if report.get('ok') else 'failed'} ({summary.get('passed', 0)}/{summary.get('total', 0)} passed)",
            f"Shared venv: {report.get('venv_path') or 'unknown'} (version: {report.get('venv_version') or 'missing'})",
            *(f"- {c.get('provider', 'unknown')}{f' [{chr(44).join(str(x) for x in r_list)}]' if isinstance(r_list := c.get('runners'), list) and r_list else ''}: {c.get('status', 'error')} ({c.get('duration_ms', 0)}ms) - {c.get('detail', '')}" for c in chk_list if isinstance(c, Mapping)),
            *(f"warning: {i}" for i in iss_list),
        ])
    elif action == "sync-env":
        r_list = report.get("runners") if isinstance(report.get("runners"), list) else []
        raw_src = report.get("source")
        src_disp = raw_src if (isinstance(raw_src, str) and raw_src and not any(ord(c) < 32 or ord(c) == 127 for c in raw_src) and not _REMOTE_SECRET_TRIGGER_RE.search(raw_src)) else "unknown"
        lines.extend([f"Status: {report.get('status')}", f"Source: {src_disp} ({report.get('source_key_count', 0)} keys)", f"Runners discovered: {report.get('runner_count', 0)}"])
        for r in r_list:
            if not isinstance(r, Mapping): continue  # noqa: E701
            state = "updated" if r.get("updated") else ("would update" if r.get("needs_update") else "up to date")
            add_k, upd_k, unc_k = (r.get(f) if _valid_env_key_list(r.get(f)) else [] for f in ("added_keys", "updated_keys", "unchanged_keys"))
            parts = [*(["added: " + ", ".join(add_k)] if add_k else []), *(["updated: " + ", ".join(upd_k)] if upd_k else []), *(["mode: 0600"] if r.get("mode_fixed") else []), f"unchanged: {len(unc_k)}"]
            r_disp = r.get("name") if _safe_runner_name(r.get("name")) else "unknown"
            lines.append(f"- {r_disp}: {state} ({'; '.join(parts)})")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="code-mower runners", description="Inspect, upgrade, smoke-check, sync-env, and onboard self-hosted audit runners.")
    sub = parser.add_subparsers(dest="command", required=True)
    p_s, p_u, p_a, p_k, p_e = sub.add_parser("status"), sub.add_parser("upgrade"), sub.add_parser("add"), sub.add_parser("smoke"), sub.add_parser("sync-env")
    p_u.set_defaults(no_cache_dir=True)
    for p, specs in (
        (p_s, ()),
        (p_u, (("--target", {"default": "latest"}), ("--dry-run", {"action": "store_true"}), ("--no-downgrade", {"action": "store_true"}), ("--no-cache-dir", {"dest": "no_cache_dir", "action": "store_true", "default": argparse.SUPPRESS, "help": "Pass --no-cache-dir to pip install (default: enabled)"}), ("--allow-cache", {"dest": "no_cache_dir", "action": "store_false", "default": argparse.SUPPRESS, "help": "Allow pip cache reuse instead of passing --no-cache-dir"}))),
        (p_a, (("--repo", {"required": True}), ("--name", {"required": True}), ("--labels", {"default": None, "help": "Comma-separated runner labels (default: derived from target host OS/arch plus self-hosted,code-mower-audit)"}), ("--enabled-var", {"default": DEFAULT_ENABLED_VAR, "help": "Repository Actions variable name to enable after runner onboarding"}), ("--replace", {"action": "store_true", "help": "Pass --replace to config.sh to replace an existing server-side runner name from an unconfigured directory"}), ("--dry-run", {"action": "store_true"}))),
        (p_k, (("--providers", {"default": ",".join(SMOKE_PROVIDERS), "help": "Comma-separated providers to smoke-check (default: claude,codex)"}), ("--timeout", {"type": float, "default": DEFAULT_SMOKE_TIMEOUT, "help": "Per-provider smoke check timeout in seconds (default: %(default)g)"}))),
    ):
        for flag, kw in (("--host", {}), ("--runners-dir", {}), ("--venv-path", {}), ("--json", {"action": "store_true"}), *specs):
            p.add_argument(flag, **kw)
    for flag, kw in (("--host", {}), ("--source", {"default": None, "help": f"Path to shared env file (default: ~/{DEFAULT_SHARED_ENV_REL})"}), ("--runners-dir", {"default": None, "help": f"Path to runners directory (default: ~/{DEFAULT_RUNNERS_DIR})"}), ("--json", {"action": "store_true"})):
        p_e.add_argument(flag, **kw)
    mode_grp = p_e.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", action="store_true", help="Preview changes without modifying runner .env files (default)")
    mode_grp.add_argument("--apply", action="store_true", help="Atomically write shared env keys to discovered runner .env files")
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            report = run_runners_status(host=args.host, runners_dir=args.runners_dir, venv_path=args.venv_path)
        elif args.command == "upgrade":
            report = upgrade_runner_venv(host=args.host, runners_dir=args.runners_dir, venv_path=args.venv_path, target=args.target, dry_run=args.dry_run, allow_downgrade=not args.no_downgrade, no_cache_dir=args.no_cache_dir)
        elif args.command == "smoke":
            report = run_runners_smoke(host=args.host, runners_dir=args.runners_dir, venv_path=args.venv_path, providers=args.providers, timeout=args.timeout)
        elif args.command == "sync-env":
            report = run_runners_sync_env(host=args.host, source=args.source, runners_dir=args.runners_dir, dry_run=not args.apply)
        else:
            report = run_runners_add(repo=args.repo, name=args.name, labels=args.labels, enabled_var=args.enabled_var, host=args.host, runners_dir=args.runners_dir, venv_path=args.venv_path, replace=args.replace, dry_run=args.dry_run)
    except (RunnerError, ValueError) as exc:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "action": args.command, "ok": False, "status": "error", "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_runners_text(report), end="\n" if args.json else "", file=sys.stdout if (args.json or report.get("ok")) else sys.stderr)
    return 0 if report.get("ok") else 1
