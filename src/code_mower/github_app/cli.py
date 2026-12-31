"""CLI and resident HTTP webhook + polling server for the Code Mower GitHub App.

Entrypoints:
- ``code-mower github-app reconcile --once``: deterministic single-shot polling
  reconciliation sweep (DB-free, ephemeral, zero disk persistence by default).
- ``code-mower github-app serve``: resident HTTP webhook receiver (``/webhook``,
  ``/healthz``) paired with mandatory periodic polling reconciliation.
- ``code-mower github-app profile-check``: inspect least-privilege profile
  permissions and ADR #1146 DB-free addendum metadata.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import signal
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TextIO

from .. import __version__, pr_budget
from . import audit_dispatch, policy_parity, worker_api
from .audit_dispatch import AuditVerdictPayload, IdempotentAuditDispatchLedger
from .auth import (
    DEFAULT_API_BASE_URL,
    GitHubAppAuthError,
    GitHubAppConfig,
    GitHubAppRateLimitError,
    InstallationPermissionError,
    InstallationRevokedError,
    InstallationTokenProvider,
    MutationsHaltedError,
    RepositoryAllowlist,
    RepositoryNotAllowedError,
)
from .client import GitHubAPIError, GitHubAppClient, RateLimitExceededError
from .debounce import DEFAULT_WEBHOOK_DEBOUNCE_SECONDS, resolve_webhook_debounce_seconds
from .dispatcher import HttpCallbackTaskDispatcher, QueuedTaskDispatcher, ReconciliationTask, TaskDispatcher, TaskDispatchError
from .gate_events import GateEventEmitter
from .profiles import (
    DB_FREE_POST_BOUNDED_STATUS_ADDENDUM,
    DB_FREE_PR_OPS_ADDENDUM,
    PermissionProfileError,
    get_profile,
    parse_repo_allowlist_modes,
)
from .reconciler import (
    DEFAULT_GATE_OVERRIDE_LABEL,
    PollSweepReport,
    PrReconcileResult,
    Reconciler,
    ReconciliationCheckpoint,
    RepoPollResult,
    validate_trusted_audit_identities,
)
from .state_store import GateStateStore, GateStateStoreError
from .webhook import MAX_WEBHOOK_BYTES, WebhookPayloadError, WebhookVerificationError

ENV_APP_ID = "CODE_MOWER_GITHUB_APP_ID"
ENV_APP_SLUG = "CODE_MOWER_GITHUB_APP_SLUG"
ENV_INSTALLATION_ID = "CODE_MOWER_GITHUB_APP_INSTALLATION_ID"
ENV_INSTALLATION_IDS = "CODE_MOWER_GITHUB_APP_INSTALLATION_IDS"
ENV_PRIVATE_KEY = "CODE_MOWER_GITHUB_APP_PRIVATE_KEY"
ENV_PRIVATE_KEY_FILE = "CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE"
ENV_WEBHOOK_SIGNING_KEY = "CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET"
ENV_PROFILE = "CODE_MOWER_GITHUB_APP_PROFILE"
ENV_REPO_ALLOWLIST = "CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST"
ENV_ACTIVE_REPOS = "CODE_MOWER_GITHUB_APP_ACTIVE_REPOS"
ENV_SHADOW_CONTEXT = "CODE_MOWER_GATE_SHADOW_CONTEXT"
ENV_GATE_OVERRIDE_LABEL = "CODE_MOWER_GATE_OVERRIDE_LABEL"
DEFAULT_HEALTHCHECK_ENDPOINT = "/livez"
HEALTHCHECK_ENDPOINTS: tuple[str, ...] = ("/livez", "/healthz", "/readyz")
BOOT_RETRY_BACKOFF_SECONDS: tuple[int, ...] = (5, 15, 30)
ENV_API_BASE_URL = "CODE_MOWER_GITHUB_APP_API_BASE_URL"
ENV_POLL_INTERVAL = "CODE_MOWER_GITHUB_APP_POLL_INTERVAL_SECONDS"
ENV_HOST = "CODE_MOWER_GITHUB_APP_HOST"
ENV_PORT = "CODE_MOWER_GITHUB_APP_PORT"
ENV_CLOUD_PORT = "PORT"
ENV_HEALTHCHECK_STATE_PATH = "CODE_MOWER_GATE_HEALTHCHECK_STATE_PATH"
DEFAULT_HEALTHCHECK_STATE_PREFIX = "code-mower-gate-healthcheck"
_HEALTHCHECK_INSTANCE_ENV_KEYS: tuple[str, ...] = (
    ENV_APP_ID,
    ENV_INSTALLATION_ID,
    ENV_INSTALLATION_IDS,
    ENV_PROFILE,
    ENV_REPO_ALLOWLIST,
    ENV_API_BASE_URL,
    ENV_HOST,
    ENV_PORT,
    ENV_CLOUD_PORT,
)
ENV_CALLBACK_URL = "CODE_MOWER_GITHUB_APP_CALLBACK_URL"
ENV_ACTIONS_READ = "CODE_MOWER_GITHUB_APP_ACTIONS_READ"
ENV_ALLOW_CHECKS_WRITE = "CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE"
ENV_ALLOW_CONFIG_READ = "CODE_MOWER_GITHUB_APP_ALLOW_CONFIG_READ"
ENV_ALLOW_POLICY_AUTO_READ = "CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ"
ENV_ALLOW_WORKER_CLONE_TOKENS = "CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS"
ENV_ALLOW_AUTO_MERGE = "CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE"
ENV_AUDIT_VERDICT_SECRET: str = "CODE_MOWER_AUDIT_VERDICT_SECRET"
ENV_AUDIT_VERDICT_TRUSTED_LANES = "CODE_MOWER_AUDIT_VERDICT_TRUSTED_LANES"
ENV_GATE_STATE_DB = "CODE_MOWER_GATE_STATE_DB"
ENV_WORKER_TOKEN: str = "CODE_MOWER_WORKER_TOKEN"
ENV_GATE_S2S_SECRET: str = "CODE_MOWER_GATE_S2S_SECRET"
PROFILE_CHOICES = ("shadow", "active", "active_pr_ops")
DEFAULT_AUDIT_VERDICT_TRUSTED_LANES = ("codex", "claude", "antigravity")
MAX_AUDIT_VERDICT_BYTES = 65_536
MAX_INTERNAL_DECISION_BYTES = worker_api.MAX_INTERNAL_DECISION_BYTES
ENV_TRUSTED_AUDIT_APP_SLUGS = "CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS"
ENV_TRUSTED_AUDIT_CREATORS = "CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_CREATORS"
ENV_OWNER_LOGINS = "CODE_MOWER_GITHUB_APP_OWNER_LOGINS"
ENV_PR_BUDGET_MAX_LOC = "CODE_MOWER_PR_BUDGET_MAX_LOC"
ENV_PR_BUDGET_MAX_FILES = "CODE_MOWER_PR_BUDGET_MAX_FILES"
ENV_WEBHOOK_DEBOUNCE_SECONDS = "CODE_MOWER_WEBHOOK_DEBOUNCE_SECONDS"


def resolve_pr_budget_thresholds(
    *,
    env: Mapping[str, str],
    max_loc: int | None = None,
    max_files: int | None = None,
) -> pr_budget.PrBudgetThresholds | None:
    """Resolve optional advisory PR budget thresholds from CLI flags or env vars."""

    def _pick(cli_val: int | None, env_key: str) -> int | None:
        if cli_val is not None:
            return cli_val
        raw = env.get(env_key, "").strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError as exc:
            raise ValueError(f"invalid {env_key}; expected a positive integer") from exc

    loc = _pick(max_loc, ENV_PR_BUDGET_MAX_LOC)
    files = _pick(max_files, ENV_PR_BUDGET_MAX_FILES)
    if loc is None and files is None:
        return None
    return pr_budget.PrBudgetThresholds(
        max_loc=pr_budget.DEFAULT_MAX_LOC if loc is None else loc,
        max_files=pr_budget.DEFAULT_MAX_FILES if files is None else files,
    )


_INVALID_HOST_CHARS = frozenset("/\\?#@")


def _validate_host_string(raw: str, *, label: str) -> str:
    """Validate and normalize a bind/probe host string (unwrapping bracketed IPv6 literals)."""

    cleaned = str(raw).strip()
    if cleaned == "":
        return ""
    if any(ch.isspace() or ord(ch) < 32 or ch in _INVALID_HOST_CHARS for ch in cleaned):
        raise ValueError(f"invalid {label}: {raw!r}")
    if cleaned.startswith("[") or cleaned.endswith("]"):
        if not (cleaned.startswith("[") and cleaned.endswith("]")):
            raise ValueError(f"invalid {label}: {raw!r}")
        inner = cleaned[1:-1]
        if "%25" in inner:
            addr_part, zone_id = inner.split("%25", 1)
            inner = f"{addr_part}%{zone_id}"
        if "%" in inner:
            addr_part, zone_id = inner.split("%", 1)
            if not zone_id or "%" in zone_id:
                raise ValueError(f"invalid {label}: {raw!r}")
        else:
            addr_part = inner
        try:
            ip = ipaddress.ip_address(addr_part)
        except ValueError as exc:
            raise ValueError(f"invalid {label}: {raw!r}") from exc
        if ip.version != 6:
            raise ValueError(f"invalid {label}: {raw!r}")
        return inner
    if ":" in cleaned:
        if "%" in cleaned:
            addr_part, zone_id = cleaned.split("%", 1)
            if not zone_id or "%" in zone_id:
                raise ValueError(f"invalid {label}: {raw!r}")
        else:
            addr_part = cleaned
        try:
            ip = ipaddress.ip_address(addr_part)
        except ValueError as exc:
            raise ValueError(f"invalid {label}: {raw!r}") from exc
        if ip.version != 6:
            raise ValueError(f"invalid {label}: {raw!r}")
    return cleaned


def _is_ipv6_host(host: str) -> bool:
    if not host or ":" not in host:
        return False
    addr_part = host.split("%", 1)[0]
    try:
        return ipaddress.ip_address(addr_part).version == 6
    except ValueError:
        return False


def resolve_serve_host(
    cli_host: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve and validate the HTTP bind host from CLI flag, env var, or default ``0.0.0.0``."""

    source = env if env is not None else os.environ
    if cli_host is not None:
        return _validate_host_string(cli_host, label="--host")
    raw_env_host = source.get(ENV_HOST)
    if raw_env_host is not None and str(raw_env_host).strip() != "":
        return _validate_host_string(raw_env_host, label=ENV_HOST)
    return "0.0.0.0"


def normalize_healthcheck_host(host: str | None) -> str:
    """Normalize a bind/target host into a concrete probe address.

    Wildcard bind addresses are normalized to their loopback counterpart:
    - ``""`` / ``"0.0.0.0"`` -> ``"127.0.0.1"``
    - ``"::"`` (or any unspecified IPv6 address, bracketed or bare) -> ``"::1"``
    Specific IPv4/IPv6 addresses (unbracketed) and hostnames are preserved as-is.
    """

    if host is None:
        return "127.0.0.1"
    cleaned = _validate_host_string(host, label="host")
    if cleaned == "":
        return "127.0.0.1"
    addr_part = cleaned.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(addr_part)
    except ValueError:
        return cleaned
    if ip.is_unspecified:
        return "::1" if ip.version == 6 else "127.0.0.1"
    return cleaned


def _format_bound_host(server_address: Sequence[Any]) -> str:
    """Format the bound host from ``server.server_address``, preserving IPv6 scope IDs."""

    bound_host = str(server_address[0])
    if len(server_address) >= 4:
        scope_id = server_address[3]
        if type(scope_id) is int and scope_id > 0 and "%" not in bound_host:
            try:
                scope_label = socket.if_indextoname(scope_id)
            except (OSError, AttributeError, ValueError):
                scope_label = str(scope_id)
            bound_host = f"{bound_host}%{scope_label}"
    return bound_host


def format_healthcheck_url(host: str | None, port: int) -> str:
    """Build the concrete ``/healthz`` probe URL, bracketing IPv6 literals (RFC 6874)."""

    probe_host = normalize_healthcheck_host(host)
    if ":" in probe_host:
        escaped = probe_host.replace("%", "%25")
        host_part = f"[{escaped}]"
    else:
        host_part = probe_host
    return f"http://{host_part}:{port}/healthz"


def _host_matches_bind(probe_host: str, bound_host: str | None) -> bool:
    """Return True if ``probe_host`` can reach a server bound on ``bound_host``."""

    if bound_host is None:
        return True
    cleaned = _validate_host_string(bound_host, label="host")
    if cleaned == "":
        return ":" not in probe_host
    addr_part = cleaned.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(addr_part)
    except ValueError:
        return cleaned.lower() == probe_host.lower()
    if ip.is_unspecified:
        if ip.version == 6:
            return True
        return ":" not in probe_host
    return cleaned.lower() == probe_host.lower()


def _split_proc_cmdline(raw_cmdline: bytes) -> list[str]:
    """Split a NUL-delimited ``/proc/<pid>/cmdline`` payload while preserving empty argv tokens."""

    if not raw_cmdline or not raw_cmdline.strip(b"\x00"):
        return []
    trimmed = raw_cmdline[:-1] if raw_cmdline.endswith(b"\x00") else raw_cmdline
    return [chunk.decode("utf-8", errors="ignore") for chunk in trimmed.split(b"\x00")]


def resolve_serve_port(
    cli_port: int | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> int:
    """Resolve and validate the HTTP serving port from CLI flag, env vars, or default 8080."""

    source = env if env is not None else os.environ
    if cli_port is not None:
        port = cli_port
        label = "--port"
    else:
        raw_app_port = source.get(ENV_PORT)
        raw_cloud_port = source.get(ENV_CLOUD_PORT)
        if raw_app_port is not None and raw_app_port != "":
            raw_port = raw_app_port
            label = ENV_PORT
        elif raw_cloud_port is not None and raw_cloud_port != "":
            raw_port = raw_cloud_port
            label = ENV_CLOUD_PORT
        else:
            return 8080
        try:
            port = int(str(raw_port).strip())
        except ValueError as exc:
            raise ValueError(
                f"invalid {label}; expected an integer port between 1 and 65535"
            ) from exc
    if type(port) is not int or not (1 <= port <= 65535):
        raise ValueError(f"invalid {label}; expected an integer port between 1 and 65535")
    return port


def _extract_cmdline_host(argv_tokens: Sequence[str]) -> str | None:
    """Extract the effective ``--host`` CLI override from a tokenized command line."""

    found: str | None = None
    idx = 0
    total = len(argv_tokens)
    while idx < total:
        token = argv_tokens[idx]
        if token == "--":
            break
        if token == "--host":
            if idx + 1 < total:
                found = argv_tokens[idx + 1]
                idx += 2
                continue
        elif token.startswith("--host="):
            found = token.split("=", 1)[1]
        idx += 1
    if found is None:
        return None
    return _validate_host_string(found, label="--host")


def _extract_cmdline_port(argv_tokens: Sequence[str]) -> int | None:
    """Extract the effective ``--port`` CLI override from a tokenized command line."""

    found: str | None = None
    idx = 0
    total = len(argv_tokens)
    while idx < total:
        token = argv_tokens[idx]
        if token == "--":
            break
        if token == "--port":
            if idx + 1 < total:
                found = argv_tokens[idx + 1]
                idx += 2
                continue
        elif token.startswith("--port="):
            found = token.split("=", 1)[1]
        idx += 1
    if found is None:
        return None
    parsed = int(found.strip())
    if not (1 <= parsed <= 65535):
        raise ValueError(f"invalid --port in process cmdline: {found!r}")
    return parsed


def _healthcheck_instance_fingerprint(env: Mapping[str, str] | None = None) -> str:
    """Compute a deterministic 12-hex instance namespace from service identity env vars."""

    source = env if env is not None else os.environ
    material = "\x00".join(
        f"{key}={str(source.get(key, '') or '').strip()}"
        for key in _HEALTHCHECK_INSTANCE_ENV_KEYS
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]


def _healthcheck_state_base_dir() -> Path:
    try:
        return Path(tempfile.gettempdir())
    except OSError:
        return Path("/tmp")


def resolve_healthcheck_state_path(
    env: Mapping[str, str] | None = None,
    *,
    pid: int | None = None,
) -> Path:
    """Resolve the runtime state path for ``serve`` (per-PID by default to avoid CLI collisions)."""

    source = env if env is not None else os.environ
    override = str(source.get(ENV_HEALTHCHECK_STATE_PATH, "") or "").strip()
    if override:
        return Path(override)
    base_dir = _healthcheck_state_base_dir()
    fingerprint = _healthcheck_instance_fingerprint(source)
    target_pid = os.getpid() if pid is None else int(pid)
    return base_dir / f"{DEFAULT_HEALTHCHECK_STATE_PREFIX}-{fingerprint}-pid-{target_pid}.json"


def _parse_healthcheck_state_record(
    data: Any,
    *,
    pid_alive: Callable[[int], bool],
) -> tuple[int, str | None, int] | None:
    """Validate a parsed state-file mapping and return ``(pid, host, port)`` if PID is alive."""

    if not isinstance(data, Mapping):
        return None
    pid = data.get("pid")
    port = data.get("port")
    raw_host = data.get("host")
    if type(pid) is not int or pid <= 0:
        return None
    if type(port) is not int or not (1 <= port <= 65535):
        return None
    parsed_host: str | None = None
    if raw_host is not None:
        if not isinstance(raw_host, str):
            return None
        try:
            parsed_host = _validate_host_string(raw_host, label="host")
        except ValueError:
            return None
    if not pid_alive(pid):
        return None
    return (pid, parsed_host, port)


def _discover_live_healthcheck_state(
    env: Mapping[str, str] | None = None,
    *,
    state_path: str | Path | None = None,
    pid_alive: Callable[[int], bool] | None = None,
    filter_host: str | None = None,
    filter_port: int | None = None,
) -> tuple[str | None, int] | None:
    """Discover the bound ``(host, port)`` from live runtime state file(s); fail closed on ambiguity."""

    alive_fn = pid_alive or _is_pid_alive
    source = env if env is not None else os.environ
    explicit_override = str(source.get(ENV_HEALTHCHECK_STATE_PATH, "") or "").strip()
    if state_path is not None or explicit_override:
        explicit_path = Path(state_path) if state_path is not None else Path(explicit_override)
        entry = _read_live_healthcheck_state(explicit_path, pid_alive=alive_fn)
        if entry is None:
            return None
        state_host, state_port = entry
        if filter_port is not None and state_port != filter_port:
            return None
        if filter_host is not None and not _host_matches_bind(filter_host, state_host):
            return None
        return (state_host, state_port)

    base_dir = _healthcheck_state_base_dir()
    fingerprint = _healthcheck_instance_fingerprint(source)
    pattern = f"{DEFAULT_HEALTHCHECK_STATE_PREFIX}-{fingerprint}-pid-*.json"
    try:
        candidates = sorted(base_dir.glob(pattern))
    except OSError:
        return None

    live_by_pid: dict[int, tuple[str | None, int]] = {}
    for candidate in candidates:
        try:
            raw = candidate.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            continue
        parsed = _parse_healthcheck_state_record(data, pid_alive=alive_fn)
        if parsed is None:
            continue
        pid, parsed_host, port = parsed
        if filter_port is not None and port != filter_port:
            continue
        if filter_host is not None and not _host_matches_bind(filter_host, parsed_host):
            continue
        live_by_pid[pid] = (parsed_host, port)

    if len(live_by_pid) == 1:
        return next(iter(live_by_pid.values()))
    if len(live_by_pid) > 1:
        raise ValueError(
            "multiple live GitHub App service instances detected for this environment; "
            f"pass --host/--port or set {ENV_HEALTHCHECK_STATE_PATH}"
        )
    return None


def _is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` refers to a currently live OS process."""

    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _write_healthcheck_state(
    state_path: Path,
    *,
    pid: int,
    port: int,
    host: str | None = None,
) -> bool:
    """Best-effort atomic write of ``{pid, host, port}`` for container healthchecks.

    Returns False without raising on read-only filesystems (e.g., ``docker run --read-only``).
    """

    record: dict[str, Any] = {"pid": pid, "port": port}
    if host is not None:
        record["host"] = _validate_host_string(host, label="host")
    payload = json.dumps(record, sort_keys=True, separators=(",", ":"))
    tmp_path: Path | None = None
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=state_path.parent,
            prefix=f".{state_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
        os.replace(tmp_path, state_path)
        return True
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def _cleanup_healthcheck_state(state_path: Path, *, pid: int) -> None:
    """Best-effort removal of the runtime healthcheck state file if still owned by ``pid``."""

    try:
        raw = state_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return
    if isinstance(data, Mapping) and data.get("pid") == pid:
        try:
            state_path.unlink(missing_ok=True)
        except OSError:
            pass


def _read_live_healthcheck_state(
    state_path: Path,
    *,
    pid_alive: Callable[[int], bool] = _is_pid_alive,
) -> tuple[str | None, int] | None:
    """Return ``(host, port)`` from ``state_path`` iff its recorded PID is alive."""

    try:
        raw = state_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    parsed = _parse_healthcheck_state_record(data, pid_alive=pid_alive)
    if parsed is None:
        return None
    _pid, parsed_host, port = parsed
    return (parsed_host, port)


def _is_github_app_serve_cmdline(tokens: Sequence[str]) -> bool:
    """Return True iff tokenized cmdline represents a ``github-app serve`` process."""

    if not tokens or "serve" not in tokens or "healthcheck" in tokens:
        return False
    serve_idx = tokens.index("serve")
    prefix = tokens[:serve_idx]
    for idx, token in enumerate(prefix):
        if token in {"code_mower.github_app", "code_mower.github_app.cli"}:
            return True
        norm = token.replace("\\", "/")
        if norm.endswith("/code_mower/github_app/cli.py") or norm.endswith(
            "/code_mower/github_app/__main__.py"
        ):
            return True
        if token == "github-app" and idx > 0:
            prev = prefix[idx - 1].replace("\\", "/")
            if prev in {"code-mower", "code_mower", "code_mower.cli"} or prev.endswith(
                "/code-mower"
            ):
                return True
    return False


def _read_proc_environ(proc_entry: Path) -> dict[str, str] | None:
    """Read ``/proc/<pid>/environ`` into a key/value map when readable, else None."""

    try:
        raw_env = (proc_entry / "environ").read_bytes()
    except OSError:
        return None
    if not raw_env:
        return None
    parsed: dict[str, str] = {}
    for item in raw_env.split(b"\x00"):
        if not item:
            continue
        text = item.decode("utf-8", errors="ignore")
        if "=" in text:
            key, val = text.split("=", 1)
            if key:
                parsed[key] = val
    return parsed


def _scan_proc_for_serve_target(
    proc_root: Path,
    *,
    env: Mapping[str, str] | None = None,
    self_pid: int | None = None,
    filter_host: str | None = None,
    filter_port: int | None = None,
) -> tuple[str | None, int | None] | None:
    """Scan active ``/proc/<pid>/cmdline`` entries for ``code_mower.github_app serve``.

    Extracts ``(--host, --port)`` CLI overrides, filters out sibling instances whose
    readable ``/proc/<pid>/environ`` has a different service-instance fingerprint, and
    fails closed on ambiguity when multiple candidate ``serve`` processes match.
    """

    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return None
    numeric_pids: list[tuple[int, Path]] = []
    for entry in entries:
        if entry.name.isdigit():
            pid = int(entry.name)
            if self_pid is not None and pid == self_pid:
                continue
            numeric_pids.append((pid, entry))
    numeric_pids.sort(key=lambda item: item[0])

    expected_fingerprint = _healthcheck_instance_fingerprint(env)
    matched_targets: list[tuple[str | None, int | None]] = []
    for _pid, entry in numeric_pids:
        try:
            raw_cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        tokens = _split_proc_cmdline(raw_cmdline)
        if not _is_github_app_serve_cmdline(tokens):
            continue
        proc_env = _read_proc_environ(entry)
        if (
            proc_env is not None
            and _healthcheck_instance_fingerprint(proc_env) != expected_fingerprint
        ):
            continue
        cmdline_host = _extract_cmdline_host(tokens)
        cmdline_port = _extract_cmdline_port(tokens)
        effective_env = proc_env if proc_env is not None else env
        if filter_port is not None:
            effective_port = (
                cmdline_port
                if cmdline_port is not None
                else resolve_serve_port(None, env=effective_env)
            )
            if effective_port != filter_port:
                continue
        if filter_host is not None:
            effective_bind_host = (
                cmdline_host
                if cmdline_host is not None
                else resolve_serve_host(None, env=effective_env)
            )
            if not _host_matches_bind(filter_host, effective_bind_host):
                continue
        matched_targets.append((cmdline_host, cmdline_port))
    if len(matched_targets) > 1:
        raise ValueError(
            "multiple live GitHub App service instances detected in /proc for this environment; "
            f"pass --host/--port or set {ENV_HEALTHCHECK_STATE_PATH}"
        )
    if len(matched_targets) == 1:
        return matched_targets[0]
    return None


def resolve_healthcheck_target(
    cli_host: str | None = None,
    cli_port: int | None = None,
    *,
    env: Mapping[str, str] | None = None,
    state_path: str | Path | None = None,
    proc_cmdline_path: str | Path | None = None,
    proc_root: str | Path = "/proc",
    pid_alive: Callable[[int], bool] | None = None,
) -> tuple[str, int]:
    """Resolve the active ``(probe_host, port)`` target for container healthchecks.

    Precedence for both host and port:
    1. Explicit ``--host`` / ``--port`` CLI overrides passed to ``healthcheck``.
    2. Live per-PID runtime state file written by ``serve`` (``{pid, host, port}``).
    3. Explicit ``proc_cmdline_path`` or active ``/proc/<pid>/cmdline`` scan across all
       numeric PIDs for ``code_mower.github_app serve`` ``--host`` / ``--port`` flags
       (handles ``--init`` + ``--read-only`` rootfs where no state file can be written).
    4. Environment variables (``CODE_MOWER_GITHUB_APP_HOST``, ``CODE_MOWER_GITHUB_APP_PORT``,
       ``PORT``) -> defaults (``127.0.0.1``, ``8080``).

    Wildcard bind addresses are normalized to loopback for probing (``0.0.0.0`` / ``""`` ->
    ``127.0.0.1``; ``::`` -> ``::1``).
    """

    explicit_host = (
        normalize_healthcheck_host(_validate_host_string(cli_host, label="--host"))
        if cli_host is not None
        else None
    )
    explicit_port = resolve_serve_port(cli_port, env=env) if cli_port is not None else None
    if explicit_host is not None and explicit_port is not None:
        return (explicit_host, explicit_port)

    state_target = _discover_live_healthcheck_state(
        env=env,
        state_path=state_path,
        pid_alive=pid_alive or _is_pid_alive,
        filter_host=explicit_host,
        filter_port=explicit_port,
    )
    if state_target is not None:
        state_host, state_port = state_target
        resolved_port = explicit_port if explicit_port is not None else state_port
        resolved_host = (
            explicit_host
            if explicit_host is not None
            else normalize_healthcheck_host(
                state_host if state_host is not None else resolve_serve_host(None, env=env)
            )
        )
        return (resolved_host, resolved_port)

    if proc_cmdline_path is not None:
        try:
            raw_cmdline = Path(proc_cmdline_path).read_bytes()
        except OSError:
            raw_cmdline = b""
        tokens = _split_proc_cmdline(raw_cmdline)
        if tokens:
            cmdline_host = _extract_cmdline_host(tokens)
            cmdline_port = _extract_cmdline_port(tokens)
            if (
                explicit_port is not None
                and cmdline_port is not None
                and cmdline_port != explicit_port
            ):
                cmdline_host = None
            resolved_port = (
                explicit_port
                if explicit_port is not None
                else (
                    cmdline_port
                    if cmdline_port is not None
                    else resolve_serve_port(None, env=env)
                )
            )
            resolved_host = (
                explicit_host
                if explicit_host is not None
                else normalize_healthcheck_host(
                    cmdline_host if cmdline_host is not None else resolve_serve_host(None, env=env)
                )
            )
            return (resolved_host, resolved_port)
    else:
        scanned_target = _scan_proc_for_serve_target(
            Path(proc_root),
            env=env,
            self_pid=os.getpid(),
            filter_host=explicit_host,
            filter_port=explicit_port,
        )
        if scanned_target is not None:
            cmdline_host, cmdline_port = scanned_target
            resolved_port = (
                explicit_port
                if explicit_port is not None
                else (
                    cmdline_port
                    if cmdline_port is not None
                    else resolve_serve_port(None, env=env)
                )
            )
            resolved_host = (
                explicit_host
                if explicit_host is not None
                else normalize_healthcheck_host(
                    cmdline_host if cmdline_host is not None else resolve_serve_host(None, env=env)
                )
            )
            return (resolved_host, resolved_port)

    resolved_host = (
        explicit_host
        if explicit_host is not None
        else normalize_healthcheck_host(resolve_serve_host(None, env=env))
    )
    resolved_port = (
        explicit_port if explicit_port is not None else resolve_serve_port(None, env=env)
    )
    return (resolved_host, resolved_port)


def resolve_healthcheck_port(
    cli_port: int | None = None,
    *,
    env: Mapping[str, str] | None = None,
    state_path: str | Path | None = None,
    proc_cmdline_path: str | Path | None = None,
    proc_root: str | Path = "/proc",
    pid_alive: Callable[[int], bool] | None = None,
) -> int:
    """Resolve the active serving port for container healthchecks."""

    if cli_port is not None:
        return resolve_serve_port(cli_port, env=env)
    _host, port = resolve_healthcheck_target(
        cli_host=None,
        cli_port=None,
        env=env,
        state_path=state_path,
        proc_cmdline_path=proc_cmdline_path,
        proc_root=proc_root,
        pid_alive=pid_alive,
    )
    return port


def run_healthcheck_probe(
    *,
    host: str = "127.0.0.1",
    port: int,
    timeout: float = 3.0,
    endpoint: str = DEFAULT_HEALTHCHECK_ENDPOINT,
) -> bool:
    """Probe ``GET <endpoint>`` on the local serving host/port; return True iff HTTP 200."""

    if endpoint not in HEALTHCHECK_ENDPOINTS:
        raise ValueError(f"invalid healthcheck endpoint: {endpoint!r}")
    probe_host = normalize_healthcheck_host(host)
    conn = http.client.HTTPConnection(probe_host, port, timeout=timeout)
    try:
        conn.request("GET", endpoint)
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _parse_csv_or_repeated(
    cli_values: Sequence[str] | None,
    env_value: str,
) -> tuple[str, ...]:
    raw_items: list[str] = []
    if cli_values is not None:
        for entry in cli_values:
            raw_items.extend(str(entry).split(","))
    elif env_value:
        raw_items.extend(str(env_value).split(","))
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        normalized = item.strip().lower()
        if normalized and normalized not in seen:
            seen.add(normalized)
            cleaned.append(normalized)
    return tuple(cleaned)


def resolve_reconciler_identities(
    *,
    env: Mapping[str, str] | None = None,
    trusted_audit_app_slugs: Sequence[str] | None = None,
    trusted_audit_creators: Sequence[str] | None = None,
    owner_logins: Sequence[str] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Resolve and validate trusted reviewer identities and owner logins from CLI/env."""

    source = env if env is not None else os.environ
    slugs = _parse_csv_or_repeated(
        trusted_audit_app_slugs,
        source.get(ENV_TRUSTED_AUDIT_APP_SLUGS, ""),
    )
    creators = _parse_csv_or_repeated(
        trusted_audit_creators,
        source.get(ENV_TRUSTED_AUDIT_CREATORS, ""),
    )
    owners = _parse_csv_or_repeated(
        owner_logins,
        source.get(ENV_OWNER_LOGINS, ""),
    )
    validate_trusted_audit_identities(
        trusted_audit_app_slugs=slugs,
        trusted_audit_creators=creators,
    )
    return slugs, creators, owners


def _load_private_key_pem(
    *,
    env: Mapping[str, str],
    private_key_file: str | None = None,
) -> str:
    file_path = private_key_file or env.get(ENV_PRIVATE_KEY_FILE, "").strip()
    if file_path:
        try:
            return Path(file_path).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            raise GitHubAppAuthError(
                f"unable to read GitHub App private key file: {file_path}"
            ) from exc
    inline = env.get(ENV_PRIVATE_KEY, "")
    if inline.strip():
        return inline
    raise GitHubAppAuthError(
        f"missing GitHub App private key; set {ENV_PRIVATE_KEY} or {ENV_PRIVATE_KEY_FILE}"
    )


def _resolve_repo_allowlist_and_modes(
    *, source: Mapping[str, str], profile: Any,
    repo_allowlist_csv: str | None = None, active_repos_csv: str | None = None, shadow_context: str | None = None,
) -> tuple[RepositoryAllowlist, dict[str, str], str | None]:
    raw_allowlist = repo_allowlist_csv if repo_allowlist_csv is not None else source.get(ENV_REPO_ALLOWLIST, "")
    resolved_active = active_repos_csv if active_repos_csv is not None else (source.get(ENV_ACTIVE_REPOS) if ENV_ACTIVE_REPOS in source else None)
    resolved_shadow = shadow_context if shadow_context is not None else source.get(ENV_SHADOW_CONTEXT)
    repos, repo_modes, validated_shadow = parse_repo_allowlist_modes(raw_allowlist, profile=profile, active_repos_csv=resolved_active, shadow_context=resolved_shadow)
    return RepositoryAllowlist(repos), repo_modes, validated_shadow


def _parse_installation_ids_spec(raw: str | Sequence[int] | None, allowlist: RepositoryAllowlist) -> tuple[tuple[int, ...], dict[str, int]]:
    if raw is None: return (), {}  # noqa: E701
    if not isinstance(raw, str):
        if any(type(i) is not int or i <= 0 for i in raw): raise GitHubAppAuthError(f"invalid {ENV_INSTALLATION_IDS}; expected positive integers")  # noqa: E701
        return tuple(dict.fromkeys(raw)), {}
    ids: list[int] = []; repo_map: dict[str, int] = {}  # noqa: E702
    for tok in (item.strip() for item in raw.split(",") if item.strip()):
        raw_repo, sep, raw_id = tok.partition("=")
        try: iid = int(raw_id.strip() if sep else tok)  # noqa: E701
        except ValueError as exc: raise GitHubAppAuthError(f"invalid {ENV_INSTALLATION_IDS} entry {tok!r}") from exc  # noqa: E701
        if iid <= 0: raise GitHubAppAuthError(f"invalid {ENV_INSTALLATION_IDS} entry {tok!r}; expected positive integer")  # noqa: E701
        if sep: repo_map[allowlist.assert_allowed(raw_repo.strip())] = iid  # noqa: E701
        if iid not in ids: ids.append(iid)  # noqa: E701
    return tuple(ids), repo_map


def build_config_from_env(
    *,
    env: Mapping[str, str] | None = None,
    app_id: str | None = None,
    app_slug: str | None = None,
    installation_id: int | None = None,
    installation_ids: str | Sequence[int] | None = None,
    private_key_file: str | None = None,
    profile_name: str | None = None,
    repo_allowlist_csv: str | None = None,
    active_repos_csv: str | None = None,
    shadow_context: str | None = None,
    api_base_url: str | None = None,
    allow_checks_write: bool | None = None,
    allow_actions_read: bool | None = None,
    allow_contents_read: bool | None = None,
    allow_worker_clone_tokens: bool | None = None,
    allow_auto_merge: bool | None = None,
) -> GitHubAppConfig:
    """Build a validated GitHubAppConfig without reading any personal user PAT."""

    source = env if env is not None else os.environ
    resolved_app_id = (app_id or source.get(ENV_APP_ID, "")).strip()
    if not resolved_app_id:
        raise GitHubAppAuthError(f"missing GitHub App ID; set {ENV_APP_ID} or pass --app-id")

    resolved_install_id = installation_id
    if resolved_install_id is None and (raw_install := source.get(ENV_INSTALLATION_ID, "").strip()):
        try:
            resolved_install_id = int(raw_install)
        except ValueError as exc:
            raise GitHubAppAuthError(f"invalid {ENV_INSTALLATION_ID}; expected a positive integer") from exc

    resolved_profile_name = (profile_name or source.get(ENV_PROFILE, "shadow")).strip()
    profile = get_profile(resolved_profile_name)

    allowlist, _repo_modes, _shadow_ctx = _resolve_repo_allowlist_and_modes(
        source=source,
        profile=profile,
        repo_allowlist_csv=repo_allowlist_csv,
        active_repos_csv=active_repos_csv,
        shadow_context=shadow_context,
    )
    resolved_install_ids, resolved_repo_installs = _parse_installation_ids_spec(installation_ids if installation_ids is not None else (source.get(ENV_INSTALLATION_IDS, "").strip() or None), allowlist)

    private_key_pem = _load_private_key_pem(env=source, private_key_file=private_key_file)
    resolved_api_base = (
        api_base_url or source.get(ENV_API_BASE_URL, DEFAULT_API_BASE_URL)
    ).strip()

    if allow_checks_write is None:
        allow_checks_write = source.get(ENV_ALLOW_CHECKS_WRITE, "").strip().lower() in {"1", "true", "yes", "on"}
    resolved_actions_read = (
        allow_actions_read
        if allow_actions_read is not None
        else source.get(ENV_ACTIONS_READ, "").strip().lower() in {"1", "true", "yes", "on"}
    )
    resolved_contents_read = allow_contents_read if allow_contents_read is not None else (profile.allows_pr_ops and source.get(ENV_ALLOW_POLICY_AUTO_READ, "").strip().lower() in {"1", "true", "yes", "on"})
    resolved_worker_clone_tokens = (
        allow_worker_clone_tokens
        if allow_worker_clone_tokens is not None
        else source.get(ENV_ALLOW_WORKER_CLONE_TOKENS, "").strip().lower() in {"1", "true", "yes", "on"}
    )
    resolved_auto_merge = allow_auto_merge if allow_auto_merge is not None else (source.get(ENV_ALLOW_AUTO_MERGE, "").strip().lower() in {"1", "true", "yes", "on"})
    resolved_app_slug = app_slug if app_slug is not None else source.get(ENV_APP_SLUG)

    config = GitHubAppConfig(
        app_id=resolved_app_id,
        installation_id=resolved_install_id,
        installation_ids=resolved_install_ids,
        repo_installations=resolved_repo_installs,
        private_key_pem=private_key_pem,
        repository_allowlist=allowlist,
        profile=profile,
        api_base_url=resolved_api_base,
        allow_checks_write=allow_checks_write,
        allow_actions_read=resolved_actions_read,
        app_slug=resolved_app_slug,
        allow_contents_read=resolved_contents_read,
        allow_worker_clone_tokens=resolved_worker_clone_tokens,
        allow_auto_merge=resolved_auto_merge,
    )
    if config.profile.mutations_enabled and not config.app_slug:
        raise GitHubAppAuthError(
            f"missing GitHub App slug for active profile; set {ENV_APP_SLUG} or pass "
            "--app-slug for cross-restart commit-status idempotence"
        )
    return config


def _utc_iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def repo_health_key(repo: str) -> str:
    """Return a deterministic anonymized repo identifier for unauthenticated health probes."""
    return "repo:" + hashlib.sha256(str(repo or "").strip().lower().encode("utf-8")).hexdigest()[:12]


def _sanitize_repo_error_category(err: str | None) -> str | None:
    if err is None:
        return None
    cleaned = str(err).strip()
    if cleaned in {"halted", "deferred_rate_limit", "dispatch_failed", "auth_unavailable"}:
        return cleaned
    if cleaned in {"head_moving", "pr_metadata_drifted"}:
        return "head_moving"
    if cleaned.startswith("HTTP ") and len(cleaned) == 8 and cleaned[5:].isdigit():
        return cleaned
    return "sweep_error"


class BackgroundPollStatus:
    """Thread-safe metadata-only health state for the resident polling loop."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._last_sweep_status: str = "never_run"
        self._last_attempt_at: str | None = None
        self._last_success_at: str | None = None
        self._last_error_at: str | None = None
        self._last_error_type: str | None = None
        self._consecutive_failures: int = 0
        self._last_error_is_rate_limit: bool = False
        self._quarantined_prs: int = 0
        self._repo_statuses: dict[str, dict[str, Any]] = {}

    @property
    def is_initializing(self) -> bool:
        with self._lock:
            return self._last_sweep_status == "never_run"

    @property
    def is_degraded(self) -> bool:
        with self._lock:
            return self._consecutive_failures > 0 or any(
                entry.get("status") == "degraded" and int(entry.get("consecutive_failures", 0)) > 0
                for entry in self._repo_statuses.values()
            )

    @property
    def has_degraded_repos(self) -> bool:
        with self._lock:
            return any(
                entry.get("status") in {"degraded", "deferred", "halted"}
                for entry in self._repo_statuses.values()
            )

    @property
    def is_healthy(self) -> bool:
        with self._lock:
            return self._consecutive_failures == 0 and (
                self._last_sweep_status == "ok"
                or (
                    self._last_sweep_status == "partial_deferred"
                    and not any(e.get("status") == "deferred" for e in self._repo_statuses.values())
                )
            )

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._last_sweep_status in {"ok", "partial", "partial_deferred"}

    def next_retry_delay_seconds(self, base_interval_seconds: int, *, rate_limit_interval_seconds: int | None = None) -> int:
        if rate_limit_interval_seconds is not None and rate_limit_interval_seconds > base_interval_seconds:
            return rate_limit_interval_seconds
        with self._lock:
            if self._last_sweep_status in {"error", "partial"} and not self._last_error_is_rate_limit and 1 <= self._consecutive_failures <= len(BOOT_RETRY_BACKOFF_SECONDS):
                return min(BOOT_RETRY_BACKOFF_SECONDS[self._consecutive_failures - 1], base_interval_seconds)
        return base_interval_seconds

    def record_success(self) -> None:
        now = _utc_iso(self._clock())
        with self._lock:
            self._last_sweep_status = "ok"
            self._last_attempt_at = now
            self._last_success_at = now
            self._last_error_type = None
            self._consecutive_failures = 0
            self._last_error_is_rate_limit = False
            self._quarantined_prs = 0

    def record_halted(self) -> None:
        now = _utc_iso(self._clock())
        with self._lock:
            self._last_sweep_status = "halted"
            self._last_attempt_at = now

    def record_error(self, error_type: str, *, rate_limited: bool = False) -> int:
        now = _utc_iso(self._clock())
        cleaned = str(error_type or "UnknownError").strip()[:64]
        with self._lock:
            self._last_sweep_status = "error"
            self._last_attempt_at = now
            self._last_error_at = now
            self._last_error_type = cleaned
            self._consecutive_failures += 1
            self._last_error_is_rate_limit = rate_limited
            return self._consecutive_failures

    def record_sweep_report(self, report: PollSweepReport) -> tuple[str, int]:
        now = _utc_iso(self._clock())
        with self._lock:
            ok_count = failed_count = halted_count = deferred_count = partial_deferred_count = 0
            live_reconciled_pr_count = deferred_pr_count = quarantined_pr_count = 0
            any_rate_limited = False
            for r in report.repositories:
                prev, err = self._repo_statuses.get(r.repo, {}), _repo_incomplete_error(r)
                repo_deferred_prs = sum(1 for pr in r.pr_results if pr.status == "deferred_rate_limit")
                repo_quarantined_prs = sum(1 for pr in r.pr_results if _is_quarantined_pr(pr))
                deferred_pr_count += repo_deferred_prs
                quarantined_pr_count += repo_quarantined_prs
                live_reconciled_pr_count += sum(
                    1
                    for pr in r.pr_results
                    if pr.status not in _ONE_SHOT_INCOMPLETE_PR_STATUSES
                    and pr.status != "skipped_fresh"
                    and not _is_quarantined_pr(pr)
                )
                any_deferred = repo_deferred_prs > 0
                non_quarantined_prs = len(r.pr_results) - repo_quarantined_prs
                all_deferred = non_quarantined_prs > 0 and repo_deferred_prs == non_quarantined_prs
                any_rate_limited = any_rate_limited or any_deferred or err in {"deferred_rate_limit", "HTTP 429", "HTTP 403"}
                if r.status == "halted":
                    st, err_cat = "halted", "halted"
                    if not report.halted: halted_count += 1  # noqa: E701
                elif err is not None:
                    st, err_cat = "degraded", _sanitize_repo_error_category(err)
                    failed_count += 1
                elif all_deferred:
                    st, err_cat = "deferred", "deferred_rate_limit"
                    deferred_count += 1
                elif any_deferred:
                    st, err_cat = "degraded", "deferred_rate_limit"
                    partial_deferred_count += 1
                else:
                    st, err_cat = "ok", None
                    ok_count += 1
                rl_only_deferred = err is None and any_deferred
                self._repo_statuses[r.repo] = {
                    "status": st, "last_attempt_at": now,
                    "last_success_at": now if (st == "ok" or (rl_only_deferred and not all_deferred)) else prev.get("last_success_at"),
                    "last_error_at": prev.get("last_error_at") if (st == "ok" or rl_only_deferred) else now,
                    "last_error": err_cat,
                    "consecutive_failures": 0 if (st == "ok" or rl_only_deferred) else int(prev.get("consecutive_failures", 0)) + 1,
                    "quarantined_prs": repo_quarantined_prs,
                }
            self._last_attempt_at = now
            self._quarantined_prs = quarantined_pr_count
            if report.halted:
                self._last_sweep_status = "halted"
                return "halted", self._consecutive_failures
            if failed_count == 0 and halted_count == 0 and deferred_count == 0 and partial_deferred_count == 0:
                self._last_sweep_status, self._last_success_at, self._last_error_type, self._consecutive_failures, self._last_error_is_rate_limit = "ok", now, None, 0, False
                return "ok", 0
            if failed_count == 0 and halted_count == 0:
                self._last_error_is_rate_limit = True
                self._last_error_type = None
                self._consecutive_failures = 0
                if deferred_pr_count > 0 and live_reconciled_pr_count == 0:
                    self._last_sweep_status = "deferred"
                elif ok_count > 0 or partial_deferred_count > 0:
                    self._last_sweep_status, self._last_success_at = "partial_deferred", now
                else:
                    self._last_sweep_status = "deferred"
                return self._last_sweep_status, 0
            self._last_error_at, self._last_error_type, self._last_error_is_rate_limit = now, ("InstallationHaltedError" if failed_count == 0 else "PartialSweepError"), any_rate_limited
            self._consecutive_failures += 1
            has_progress = live_reconciled_pr_count > 0 or (failed_count == 0 and halted_count > 0 and ok_count > 0)
            self._last_sweep_status = "partial" if has_progress else "error"
            self._last_success_at = now if has_progress else self._last_success_at
            return self._last_sweep_status, self._consecutive_failures

    def to_dict(self, *, include_repositories: bool = False) -> dict[str, Any]:
        with self._lock:
            out: dict[str, Any] = {
                "last_sweep_status": self._last_sweep_status,
                "last_attempt_at": self._last_attempt_at,
                "last_success_at": self._last_success_at,
                "last_error_at": self._last_error_at,
                "last_error_type": self._last_error_type,
                "consecutive_failures": self._consecutive_failures,
                "quarantined_prs": self._quarantined_prs,
            }
            if include_repositories:
                out["repositories"] = {repo_health_key(k): dict(v) for k, v in sorted(self._repo_statuses.items())}
            return out


_INCOMPLETE_PR_STATUSES = frozenset({"error", "head_moving"})
_ONE_SHOT_INCOMPLETE_PR_STATUSES = _INCOMPLETE_PR_STATUSES | frozenset({"deferred_rate_limit"})
_QUARANTINED_PR_ERRORS = frozenset({"lineage_contract_error"})


def _is_quarantined_pr(pr: PrReconcileResult) -> bool:
    return pr.status == "quarantined" or (pr.status == "error" and pr.error in _QUARANTINED_PR_ERRORS)


def _repo_incomplete_error(
    repo: RepoPollResult,
    *,
    include_deferred: bool = False,
    include_quarantined: bool = False,
) -> str | None:
    incomplete_statuses = _ONE_SHOT_INCOMPLETE_PR_STATUSES if include_deferred else _INCOMPLETE_PR_STATUSES
    if repo.status in {"error", "halted"}:
        return repo.error or ("halted" if repo.status == "halted" else "repo_error")
    return next(
        (
            pr.error or pr.status
            for pr in repo.pr_results
            if (include_quarantined and _is_quarantined_pr(pr))
            or (pr.status in incomplete_statuses and not _is_quarantined_pr(pr))
        ),
        None,
    )


def _report_is_incomplete(
    report: PollSweepReport,
    *,
    include_deferred: bool = False,
    include_quarantined: bool = False,
) -> bool:
    return any(
        _repo_incomplete_error(
            repo,
            include_deferred=include_deferred,
            include_quarantined=include_quarantined,
        )
        is not None
        for repo in report.repositories
    )


_STRUCTURED_LOG_LOCK = threading.Lock()


def _emit_structured_log(stream: TextIO, payload: Mapping[str, Any]) -> None:
    line = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    try:
        with _STRUCTURED_LOG_LOCK:
            stream.write(line)
            stream.flush()
    except (OSError, ValueError):
        return


def _is_queued_result_incomplete(result: Any) -> bool:
    items = result if isinstance(result, list) else ([result] if isinstance(result, PrReconcileResult) else [])
    return any(isinstance(i, PrReconcileResult) and i.status in {"error", "head_moving", "halted"} for i in items)


def _log_reconcile_verdict(result: PrReconcileResult, *, out_stream: TextIO | None = None) -> None:
    if result.verdict is None and result.status not in {"published", "skipped_unchanged", "shadow_observed", "quarantined", "error", "head_moving", "halted"}:
        return
    v = result.verdict
    _emit_structured_log(out_stream if out_stream is not None else sys.stdout, {"event": "github_app_verdict", "repo": result.repo, "pr_number": result.pr_number, "head_sha": result.head_sha[:12], "source": result.source, "profile": result.profile, "status": result.status, "state": v.state if v else None, "context": v.context if v else None, "reasons": list(v.reasons) if v else [], **({"error": result.error} if result.status == "quarantined" and result.error else {})})


def _log_webhook_task_results(_task: ReconciliationTask, result: Any, *, out_stream: TextIO | None = None) -> None:
    for item in (result if isinstance(result, list) else ([result] if isinstance(result, PrReconcileResult) else [])):
        if isinstance(item, PrReconcileResult):
            _log_reconcile_verdict(item, out_stream=out_stream)


def _log_webhook_task_error(task: ReconciliationTask, exc: Exception, *, err_stream: TextIO | None = None) -> None:
    _emit_structured_log(err_stream if err_stream is not None else sys.stderr, {"event": "github_app_webhook_worker_error", "repo": task.repo, "pr_number": task.pr_number, "task_id": task.task_id, "error_type": type(exc).__name__})


def run_background_poll_cycle(
    reconciler: Reconciler,
    poll_status: BackgroundPollStatus,
    *,
    out_stream: TextIO | None = None,
    err_stream: TextIO | None = None,
) -> None:
    """Execute one background polling sweep and record structured failure status."""

    target_out = out_stream if out_stream is not None else sys.stdout
    target_err = err_stream if err_stream is not None else sys.stderr
    try:
        report = reconciler.poll_once()
    except Exception as exc:
        error_type = type(exc).__name__
        failures = poll_status.record_error(
            error_type,
            rate_limited=isinstance(exc, (GitHubAppRateLimitError, RateLimitExceededError)),
        )
        print(
            json.dumps(
                {
                    "event": "github_app_poll_error",
                    "error_type": error_type,
                    "consecutive_failures": failures,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=target_err,
        )
        return

    outcome, failures = poll_status.record_sweep_report(report)
    evaluated_prs, state_counts = 0, {}
    for repo_res in report.repositories:
        for pr_res in repo_res.pr_results:
            if pr_res.verdict is not None:
                evaluated_prs += 1
                state_counts[pr_res.verdict.state] = state_counts.get(pr_res.verdict.state, 0) + 1
            _log_reconcile_verdict(pr_res, out_stream=target_out)
    quarantined_prs = sum(1 for r in report.repositories for pr in r.pr_results if _is_quarantined_pr(pr))
    _emit_structured_log(target_out, {"event": "github_app_poll_sweep", "profile": report.profile, "outcome": outcome, "halted": report.halted, "repos_total": len(report.repositories), "repos_not_modified": sum(1 for r in report.repositories if r.not_modified), "open_prs": sum(r.open_pr_count for r in report.repositories), "evaluated_prs": evaluated_prs, "quarantined_prs": quarantined_prs, "verdict_states": state_counts})
    if outcome in {"partial", "error"}:
        print(
            json.dumps(
                {
                    "event": "github_app_poll_partial_error",
                    "error_type": "PartialSweepError",
                    "outcome": outcome,
                    "consecutive_failures": failures,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=target_err,
        )


DEFAULT_WEBHOOK_REQUEST_TIMEOUT_SECONDS = 15.0


def create_webhook_http_server(
    reconciler: Reconciler,
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
    poll_status: BackgroundPollStatus | None = None,
    request_timeout_seconds: float = DEFAULT_WEBHOOK_REQUEST_TIMEOUT_SECONDS,
    audit_verdict_secret: str | None = None,
    audit_verdict_trusted_lanes: Sequence[str] | None = None,
    audit_dispatch_ledger: IdempotentAuditDispatchLedger | None = None,
    on_audit_verdict: Callable[[AuditVerdictPayload], Any] | None = None,
    state_store: GateStateStore | None = None,
    worker_token: str | None = None,
    gate_s2s_secret: str | None = None,
) -> ThreadingHTTPServer:
    """Serve health checks, GitHub webhooks, signed audit verdicts, and worker APIs."""

    if (
        (audit_verdict_secret is not None and not isinstance(audit_verdict_secret, str))
        or (worker_token is not None and not isinstance(worker_token, str))
        or (gate_s2s_secret is not None and not isinstance(gate_s2s_secret, str))
    ):
        raise ValueError("audit/worker secret must be a string")
    if state_store is not None and not isinstance(state_store, GateStateStore):
        raise ValueError("invalid state_store")
    if state_store is not None and reconciler.state_store is not None and reconciler.state_store is not state_store:
        raise ValueError("state_store conflicts with reconciler.state_store")
    resolved_secret, resolved_worker_token = (audit_verdict_secret or "").strip(), (worker_token or "").strip()
    resolved_s2s_secret = (gate_s2s_secret or "").strip()
    worker_api_enabled = state_store is not None and bool(resolved_worker_token)
    verdict_enabled = bool(resolved_secret) or worker_api_enabled
    lanes = DEFAULT_AUDIT_VERDICT_TRUSTED_LANES if audit_verdict_trusted_lanes is None else audit_verdict_trusted_lanes
    if not isinstance(lanes, Sequence) or isinstance(lanes, (str, bytes)):
        raise ValueError("audit_verdict_trusted_lanes must be a sequence of lane names")
    trusted_lanes = tuple(audit_dispatch._lanes(lanes))
    if audit_dispatch_ledger is not None and not isinstance(audit_dispatch_ledger, IdempotentAuditDispatchLedger):
        raise ValueError("invalid audit_dispatch_ledger")
    if on_audit_verdict is not None and not callable(on_audit_verdict):
        raise ValueError("on_audit_verdict must be callable")

    if not math.isfinite(request_timeout_seconds) or request_timeout_seconds <= 0:
        raise ValueError(
            f"request_timeout_seconds must be a finite positive number: {request_timeout_seconds!r}"
        )

    class _WebhookHandler(BaseHTTPRequestHandler):
        timeout = float(request_timeout_seconds)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Metadata-only silence in default server handler; never log raw headers/bodies.
            return

        def _read_bounded_body(self, content_length: int) -> bytes:
            """Read exact ``content_length`` bytes within ``request_timeout_seconds``."""

            if content_length == 0:
                return b""
            deadline = time.monotonic() + self.timeout
            chunks: list[bytes] = []
            remaining = content_length
            read_chunk = getattr(self.rfile, "read1", self.rfile.read)
            while remaining > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("webhook request body read deadline exceeded")
                self.connection.settimeout(left)
                chunk = read_chunk(min(remaining, 65536))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            self.connection.settimeout(self.timeout)
            return b"".join(chunks)

        def _send_json(
            self,
            status: int,
            payload: Mapping[str, Any],
            *,
            extra_headers: Mapping[str, str] | None = None,
        ) -> None:
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                if extra_headers:
                    for header_name, header_val in extra_headers.items():
                        self.send_header(header_name, header_val)
                self.end_headers()
                self.wfile.write(encoded)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/worker/status" and worker_api_enabled:
                assert state_store is not None
                st, pl, extra = worker_api.handle_worker_status(self.headers.get_all("Authorization", []), state_store=state_store, worker_token=resolved_worker_token)
                return self._send_json(st, pl, extra_headers=extra)
            if self.path in HEALTHCHECK_ENDPOINTS:
                halted = reconciler.client.token_provider.is_halted
                owner_action = reconciler.client.token_provider.owner_action
                if halted:
                    health_status = "halted"
                    http_status = 503
                elif self.path == "/livez":
                    health_status, http_status = "ok", 200
                elif poll_status is not None and poll_status.is_initializing:
                    health_status = "initializing"
                    http_status = 503
                elif poll_status is not None and (not poll_status.is_ready or (self.path == "/healthz" and (poll_status.is_degraded or not poll_status.is_healthy))):
                    health_status = "degraded"
                    http_status = 503
                elif poll_status is not None and (poll_status.is_degraded or not poll_status.is_healthy or (self.path == "/readyz" and poll_status.has_degraded_repos)):
                    health_status, http_status = "degraded", 200
                else:
                    health_status = "ok"
                    http_status = 200
                body: dict[str, Any] = {
                    "schema": "code_mower.githubAppHealth.v1",
                    "status": health_status,
                    "profile": reconciler.client.profile.name,
                    "allowlist_count": len(reconciler.client.allowlist.repositories),
                    "owner_action": owner_action.to_dict() if owner_action else None,
                }
                if self.path != "/livez" and poll_status is not None:
                    poll_dict = poll_status.to_dict(include_repositories=(self.path == "/readyz"))
                    body["poll_loop"] = poll_dict
                    if self.path == "/readyz":
                        body["repositories"] = poll_dict["repositories"]
                        body["shadow_status_context"] = reconciler.shadow_status_context
                if self.path == "/readyz":
                    body["version"] = __version__
                    body["installations"] = reconciler.client.token_provider.health_snapshot()
                    body["policy_auto_read_enabled"] = (
                        getattr(reconciler.client, "allow_policy_auto_read", False) is True
                        or getattr(reconciler.client, "allow_private_policy_read", False) is True
                    )
                    body["worker_clone_tokens_enabled"] = (
                        getattr(
                            getattr(reconciler.client.token_provider, "config", None),
                            "allow_worker_clone_tokens",
                            False,
                        )
                        is True
                    )
                    body["auto_merge_enabled"] = getattr(reconciler.client, "allow_auto_merge", False) is True
                    body["worker_api_enabled"] = worker_api_enabled
                    body["webhook_debounce_seconds"] = reconciler.webhook_debounce_seconds
                if self.path == "/readyz" and state_store is not None:
                    try:
                        body["worker_pool"] = worker_api.build_readyz_worker_pool(state_store)
                    except (GateStateStoreError, sqlite3.Error):
                        body["status"], http_status = "degraded", 503
                self._send_json(http_status, body)
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            is_verdict = self.path == "/audit-verdicts" and verdict_enabled
            is_internal_decision = self.path == "/internal/decisions"
            worker_limit = worker_api.WORKER_POST_LIMITS.get(self.path) if worker_api_enabled else None
            is_worker_route = worker_limit is not None
            strict_framing = is_verdict or is_worker_route or is_internal_decision
            if self.path != "/webhook" and not strict_framing:
                self._send_json(404, {"error": "not_found"})
                return
            raw_len = self.headers.get("Content-Length", "")
            try:
                if strict_framing and ("Transfer-Encoding" in self.headers or len(self.headers.get_all("Content-Length", [])) != 1
                                       or not re.fullmatch(r"-?[0-9]+", raw_len.strip())):
                    raise ValueError("invalid content length")
                content_length = int(raw_len)
            except ValueError:
                self._send_json(400, {"error": "invalid_content_length"})
                return
            max_bytes = (
                MAX_AUDIT_VERDICT_BYTES if is_verdict
                else (MAX_INTERNAL_DECISION_BYTES if is_internal_decision
                      else (worker_limit if is_worker_route else MAX_WEBHOOK_BYTES))
            )
            if content_length < 0 or content_length > max_bytes:
                self._send_json(413, {"error": "payload_too_large"})
                return

            try:
                raw_body = self._read_bounded_body(content_length)
            except TimeoutError:
                self.close_connection = True
                try:
                    self.connection.settimeout(min(self.timeout, 5.0))
                    self._send_json(408, {"error": "request_timeout"})
                except OSError:
                    pass
                return
            except OSError:
                self.close_connection = True
                return
            if len(raw_body) < content_length:
                self.close_connection = True
                try:
                    self._send_json(400, {"error": "incomplete_body"})
                except OSError:
                    pass
                return
            if is_verdict:
                return self._send_json(*worker_api.handle_audit_verdict(self.headers.get_all("X-Code-Mower-Signature-256", []), raw_body, reconciler=reconciler, audit_verdict_secret=resolved_secret, worker_token=resolved_worker_token, state_store=state_store, trusted_lanes=trusted_lanes, audit_dispatch_ledger=audit_dispatch_ledger, on_audit_verdict=on_audit_verdict))
            if is_internal_decision:
                return self._send_json(*worker_api.handle_internal_decision(self.headers.get_all("X-Code-Mower-Signature-256", []), raw_body, reconciler=reconciler, state_store=state_store, gate_s2s_secret=resolved_s2s_secret))
            if is_worker_route:
                assert state_store is not None
                if self.path in worker_api.WORKER_CONTROL_PATHS:
                    st, pl, extra = worker_api.handle_worker_drain_control(
                        self.path, self.headers.get_all("Authorization", []), raw_body, state_store=state_store, worker_token=resolved_worker_token
                    )
                    return self._send_json(st, pl, extra_headers=extra)
                return self._send_json(*worker_api.dispatch_worker_post(self.path, self.headers.get_all("X-Code-Mower-Signature-256", []), raw_body, state_store=state_store, worker_token=resolved_worker_token, reconciler=reconciler))
            header_map = {k: v for k, v in self.headers.items()}
            try:
                result = reconciler.handle_webhook(header_map, raw_body)
            except WebhookVerificationError:
                self._send_json(401, {"error": "invalid_signature"})
                return
            except WebhookPayloadError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except GitHubAppRateLimitError as exc:
                extra_headers: dict[str, str] = {}
                payload: dict[str, Any] = {
                    "error": "rate_limited",
                    "retryable": True,
                    "upstream_status": exc.http_status,
                }
                if exc.retry_after_seconds is not None and exc.retry_after_seconds > 0:
                    retry_after_int = max(1, int(math.ceil(exc.retry_after_seconds)))
                    extra_headers["Retry-After"] = str(retry_after_int)
                    payload["retry_after_seconds"] = retry_after_int
                self._send_json(503, payload, extra_headers=extra_headers)
                return
            except (
                InstallationRevokedError,
                InstallationPermissionError,
                MutationsHaltedError,
            ) as exc:
                self._send_json(
                    503,
                    {
                        "status": "halted",
                        "owner_action": exc.diagnostic.to_dict(),
                    },
                )
                return
            except (GateStateStoreError, sqlite3.Error):
                self._send_json(503, {"error": "state_store_unavailable", "retryable": True})
                return
            except GitHubAppAuthError:
                self._send_json(503, {"error": "auth_unavailable", "retryable": True})
                return
            except (TaskDispatchError, GitHubAPIError) as exc:
                extra_headers = {}
                payload = {"error": "dispatch_failed", "retryable": True}
                if isinstance(exc, RateLimitExceededError) and exc.retry_after_seconds > 0:
                    retry_after_int = max(1, int(math.ceil(exc.retry_after_seconds)))
                    extra_headers["Retry-After"] = str(retry_after_int)
                    payload["error"] = "rate_limited"
                    payload["retry_after_seconds"] = retry_after_int
                self._send_json(503, payload, extra_headers=extra_headers)
                return

            if result.status == "halted":
                status_code = 503
            elif result.status == "debounced" or (result.dispatch_receipt is not None and result.dispatch_receipt.mode in {"queued", "debounced"}):
                status_code = 202
            else:
                status_code = 200
            self._send_json(status_code, result.to_dict())

    class _WebhookHTTPServer(ThreadingHTTPServer):
        def handle_error(self, request: Any, client_address: Any) -> None:
            exc = sys.exc_info()[1]
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                return
            super().handle_error(request, client_address)

    bind_host = _validate_host_string(host, label="host")
    if _is_ipv6_host(bind_host):

        class _IPv6ThreadingHTTPServer(_WebhookHTTPServer):
            address_family = socket.AF_INET6

        bind_address: Any = (bind_host, port)
        if "%" in bind_host:
            addrinfos = socket.getaddrinfo(bind_host, port, socket.AF_INET6, socket.SOCK_STREAM)
            if not addrinfos:
                raise OSError(f"unable to resolve scoped IPv6 bind host: {bind_host!r}")
            bind_address = addrinfos[0][4]
        return _IPv6ThreadingHTTPServer(bind_address, _WebhookHandler)
    return _WebhookHTTPServer((bind_host, port), _WebhookHandler)


def _add_common_app_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--app-id", default=None, help=f"GitHub App ID (env: {ENV_APP_ID})")
    parser.add_argument(
        "--app-slug",
        default=None,
        help=(
            "GitHub App URL slug (e.g. code-mower-gate) used to derive <app-slug>[bot] "
            "for cross-restart commit-status idempotence in active mode "
            f"(env: {ENV_APP_SLUG})"
        ),
    )
    parser.add_argument(
        "--installation-id",
        type=int,
        default=None,
        help=f"GitHub App installation ID (env: {ENV_INSTALLATION_ID})",
    )
    parser.add_argument("--installation-ids", default=None, help=f"Comma-separated installation IDs or owner/repo=id mappings (env: {ENV_INSTALLATION_IDS})")
    parser.add_argument(
        "--private-key-file",
        default=None,
        help=f"Path to GitHub App PEM private key (env: {ENV_PRIVATE_KEY_FILE})",
    )
    parser.add_argument(
        "--profile",
        choices=PROFILE_CHOICES,
        default=None,
        help=f"Permission profile (env: {ENV_PROFILE}, default: shadow)",
    )
    parser.add_argument(
        "--repo-allowlist",
        default=None,
        help=f"Comma-separated owner/repo or owner/*[:shadow|:active] allowlist (env: {ENV_REPO_ALLOWLIST})",
    )
    parser.add_argument("--active-repos", default=None, help=f"Allowlisted active repos (env: {ENV_ACTIVE_REPOS})")
    parser.add_argument("--shadow-context", default=None, help=f"Shadow publish context (env: {ENV_SHADOW_CONTEXT})")
    parser.add_argument("--gate-override-label", default=None, help=f"Owner gate override label (env: {ENV_GATE_OVERRIDE_LABEL})")
    parser.add_argument(
        "--api-base-url",
        default=None,
        help=f"GitHub API base URL (env: {ENV_API_BASE_URL})",
    )
    parser.add_argument(
        "--checkpoint-file",
        default=None,
        help="Optional metadata-only JSON checkpoint path (omitted for zero-disk mode)",
    )
    parser.add_argument(
        "--callback-url",
        default=None,
        help=f"Optional HTTPS callback URL for pluggable task dispatch (env: {ENV_CALLBACK_URL})",
    )
    parser.add_argument("--allow-checks-write", action="store_true", default=None,
                        help=f"Opt in to optional checks: write (env: {ENV_ALLOW_CHECKS_WRITE})")
    parser.add_argument("--allow-policy-auto-read", action="store_true", default=None,
                        help=f"Opt in to bounded default-branch .code-mower/policy.yml auto-read (env: {ENV_ALLOW_POLICY_AUTO_READ})")
    parser.add_argument("--allow-auto-merge", action="store_true", default=None,
                        help=f"Opt in to bounded Cloud Gate squash auto-merge on active_pr_ops (env: {ENV_ALLOW_AUTO_MERGE})")
    parser.add_argument(
        "--allow-worker-clone-tokens",
        action="store_true",
        default=None,
        help=(
            "Opt in to short-lived per-lease read-only worker clone tokens on active_pr_ops "
            f"(env: {ENV_ALLOW_WORKER_CLONE_TOKENS})"
        ),
    )
    parser.add_argument(
        "--actions-read",
        action="store_true",
        default=None,
        help=(
            "Opt in to optional actions: read for verifying internal CI housekeeping "
            f"workflow runs via /actions/runs/{{run_id}} (env: {ENV_ACTIONS_READ})"
        ),
    )
    parser.add_argument(
        "--trusted-audit-app-slug",
        action="append",
        default=None,
        help=(
            "Dedicated external reviewer or Cloud Gate GitHub App slug(s) trusted for "
            "code-mower/audit/<lane> check runs via app.slug (repeatable or comma-separated; "
            f"github-actions forbidden; env: {ENV_TRUSTED_AUDIT_APP_SLUGS})"
        ),
    )
    parser.add_argument(
        "--trusted-audit-creator",
        action="append",
        default=None,
        help=(
            "Dedicated external reviewer bot login(s) trusted as check-run creator metadata "
            "(repeatable or comma-separated; "
            f"github-actions[bot] forbidden; env: {ENV_TRUSTED_AUDIT_CREATORS})"
        ),
    )
    parser.add_argument(
        "--owner-login",
        action="append",
        default=None,
        help=(
            "Repository owner GitHub login(s) whose exact-HEAD APPROVED PR review unblocks "
            "protected-path and test-integrity guardrails (repeatable or comma-separated; "
            f"env: {ENV_OWNER_LOGINS})"
        ),
    )
    parser.add_argument(
        "--max-loc",
        type=int,
        default=None,
        help=f"Advisory PR budget max changed LOC (default: {pr_budget.DEFAULT_MAX_LOC}; env: {ENV_PR_BUDGET_MAX_LOC})",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=None,
        help=f"Advisory PR budget max changed files (default: {pr_budget.DEFAULT_MAX_FILES}; env: {ENV_PR_BUDGET_MAX_FILES})",
    )


def build_parser(*, default_profile: str = "shadow") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="code-mower github-app",
        description="DB-free GitHub App service credentials and deterministic event reconciliation.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    reconcile_parser = subparsers.add_parser(
        "reconcile",
        help="Run polling-first reconciliation over allowlisted repositories.",
    )
    _add_common_app_args(reconcile_parser)
    reconcile_parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single deterministic polling reconciliation pass and exit.",
    )
    reconcile_parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass cached ETag on this sweep to force full open-PR evaluation.",
    )
    reconcile_parser.add_argument(
        "--repo",
        action="append",
        default=None,
        help="Optional subset repository (must be in allowlist). May be repeated.",
    )
    reconcile_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    serve_parser = subparsers.add_parser(
        "serve",
        help="Run resident webhook receiver with mandatory periodic polling sweeps.",
    )
    _add_common_app_args(serve_parser)
    serve_parser.add_argument(
        "--host",
        default=None,
        help=f"HTTP bind host (env: {ENV_HOST}, default: 0.0.0.0).",
    )
    serve_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"HTTP bind port (env: {ENV_PORT} or {ENV_CLOUD_PORT}, default: 8080).",
    )
    serve_parser.add_argument(
        "--poll-interval-seconds",
        type=int,
        default=None,
        help=f"Periodic polling sweep interval in seconds (env: {ENV_POLL_INTERVAL}, default: 120).",
    )
    serve_parser.add_argument(
        "--webhook-secret",
        default=None,
        help=f"GitHub webhook HMAC secret (env: {ENV_WEBHOOK_SIGNING_KEY}).",
    )
    serve_parser.add_argument(
        "--webhook-debounce-seconds",
        default=None,
        help=f"Trailing-edge CI webhook debounce window in [0, 10]s (env: {ENV_WEBHOOK_DEBOUNCE_SECONDS}, default: {DEFAULT_WEBHOOK_DEBOUNCE_SECONDS:g}).",
    )

    profile_parser = subparsers.add_parser(
        "profile-check",
        help="Print least-privilege profile permissions and ADR #1146 addendum.",
    )
    profile_parser.add_argument(
        "--profile",
        choices=PROFILE_CHOICES,
        default=default_profile,
        help="Profile to inspect.",
    )
    profile_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    health_parser = subparsers.add_parser(
        "healthcheck",
        help="Probe the local health endpoint (default: /livez) on the active serving host and port.",
    )
    health_parser.add_argument(
        "--host",
        default=None,
        help=(
            "Optional explicit healthcheck target host "
            f"(defaults to active serve bind host, {ENV_HOST}, or 127.0.0.1)."
        ),
    )
    health_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=(
            "Optional explicit port "
            f"(defaults to active serve port, {ENV_PORT}, {ENV_CLOUD_PORT}, or 8080)."
        ),
    )
    health_parser.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="Probe timeout in seconds (default: 3.0).",
    )
    health_parser.add_argument("--endpoint", choices=HEALTHCHECK_ENDPOINTS, default=DEFAULT_HEALTHCHECK_ENDPOINT, help="Health endpoint to probe.")

    return parser


def _build_reconciler_from_args(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str] | None = None,
    webhook_secret: str | None = None,
    async_webhooks: bool = False,
    state_store: GateStateStore | None = None,
) -> Reconciler:
    source = env if env is not None else os.environ
    policy_parity.assert_no_removed_repo_policy_env(source)
    allow_policy_auto_read = bool(getattr(args, "allow_policy_auto_read", None)) or source.get(ENV_ALLOW_POLICY_AUTO_READ, "").strip().lower() in {"1", "true", "yes", "on"}
    resolved_prof = (args.profile or source.get(ENV_PROFILE, "shadow")).strip().lower()
    config = build_config_from_env(
        env=source,
        app_id=args.app_id,
        app_slug=args.app_slug,
        installation_id=args.installation_id,
        installation_ids=args.installation_ids,
        private_key_file=args.private_key_file,
        profile_name=args.profile,
        repo_allowlist_csv=args.repo_allowlist,
        active_repos_csv=args.active_repos,
        shadow_context=args.shadow_context,
        api_base_url=args.api_base_url,
        allow_actions_read=True if args.actions_read else None,
        allow_checks_write=True if args.allow_checks_write else None,
        allow_contents_read=True if (allow_policy_auto_read and resolved_prof == "active_pr_ops") else None,
        allow_worker_clone_tokens=True if getattr(args, "allow_worker_clone_tokens", None) else None,
        allow_auto_merge=True if getattr(args, "allow_auto_merge", None) else None,
    )
    _allowlist, repo_modes, shadow_status_context = _resolve_repo_allowlist_and_modes(
        source=source,
        profile=config.profile,
        repo_allowlist_csv=args.repo_allowlist,
        active_repos_csv=args.active_repos,
        shadow_context=args.shadow_context,
    )
    trusted_app_slugs, trusted_creators, owner_logins = resolve_reconciler_identities(
        env=source,
        trusted_audit_app_slugs=args.trusted_audit_app_slug,
        trusted_audit_creators=args.trusted_audit_creator,
        owner_logins=args.owner_login,
    )
    token_provider = InstallationTokenProvider(config)
    repo_status_contexts = (
        {
            slug: ("code-mower/gate" if mode == "active" else shadow_status_context)
            for slug, mode in repo_modes.items()
        }
        if config.profile.mutations_enabled
        else None
    )
    allow_config_read = allow_policy_auto_read or source.get(ENV_ALLOW_CONFIG_READ, "").strip().lower() in {"1", "true", "yes", "on"}
    client = GitHubAppClient(
        token_provider,
        shadow_status_context=shadow_status_context,
        repo_status_contexts=repo_status_contexts,
        allow_single_file_config_read=allow_config_read,
        allow_policy_auto_read=allow_policy_auto_read,
        allow_private_policy_read=config.allow_contents_read,
        allow_auto_merge=config.allow_auto_merge,
    )
    checkpoint = (
        ReconciliationCheckpoint.load(Path(args.checkpoint_file))
        if args.checkpoint_file
        else ReconciliationCheckpoint()
    )
    callback_url = (args.callback_url or source.get(ENV_CALLBACK_URL, "")).strip()
    dispatcher: TaskDispatcher | None = HttpCallbackTaskDispatcher(callback_url) if callback_url else None
    budget_thresholds = resolve_pr_budget_thresholds(
        env=source,
        max_loc=args.max_loc,
        max_files=args.max_files,
    )
    if args.gate_override_label is not None:
        gate_override_label = args.gate_override_label.strip()
    elif ENV_GATE_OVERRIDE_LABEL in source:
        gate_override_label = source[ENV_GATE_OVERRIDE_LABEL].strip()
    else:
        gate_override_label = DEFAULT_GATE_OVERRIDE_LABEL
    cli_debounce = getattr(args, "webhook_debounce_seconds", None)
    webhook_debounce_seconds = (
        resolve_webhook_debounce_seconds(cli_debounce, default=DEFAULT_WEBHOOK_DEBOUNCE_SECONDS, allow_blank_default=False)
        if async_webhooks and cli_debounce is not None
        else (resolve_webhook_debounce_seconds(source.get(ENV_WEBHOOK_DEBOUNCE_SECONDS), default=DEFAULT_WEBHOOK_DEBOUNCE_SECONDS) if async_webhooks and dispatcher is None else 0.0)
    )
    reconciler = Reconciler(
        client,
        webhook_secret=webhook_secret,
        dispatcher=dispatcher,
        checkpoint=checkpoint,
        trusted_audit_app_slugs=trusted_app_slugs,
        trusted_audit_creators=trusted_creators,
        owner_logins=owner_logins,
        budget_thresholds=budget_thresholds,
        repo_modes=repo_modes,
        shadow_status_context=shadow_status_context,
        gate_override_label=gate_override_label,
        state_store=state_store,
        webhook_debounce_seconds=webhook_debounce_seconds,
        gate_event_emitter=GateEventEmitter.from_env(source),
    )
    if async_webhooks and dispatcher is None:
        def _on_res(task: ReconciliationTask, result: Any) -> None:
            if _is_queued_result_incomplete(result):
                reconciler.invalidate_poll_freshness(task.repo, task.pr_number)
            _log_webhook_task_results(task, result)

        def _on_err(task: ReconciliationTask, exc: Exception) -> None:
            reconciler.invalidate_poll_freshness(task.repo, task.pr_number)
            _log_webhook_task_error(task, exc)

        reconciler._dispatcher = QueuedTaskDispatcher(
            reconciler.execute_task,
            inline_sources=("poll",),
            on_result=_on_res,
            on_error=_on_err,
            forget_delivery=reconciler.forget_delivery,
            ack_delivery=reconciler.clear_coalesced_deliveries,
            is_result_incomplete=_is_queued_result_incomplete,
        )
    return reconciler


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    reconciler: Reconciler | None = None,
    on_audit_verdict: Callable[[AuditVerdictPayload], Any] | None = None,
    audit_dispatch_ledger: IdempotentAuditDispatchLedger | None = None,
) -> int:
    source = env if env is not None else os.environ
    default_profile = source.get(ENV_PROFILE, "").strip() or "shadow"
    parser = build_parser(default_profile=default_profile)
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.subcommand == "healthcheck":
        try:
            probe_host, probe_port = resolve_healthcheck_target(
                cli_host=args.host,
                cli_port=args.port,
                env=source,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        healthy = run_healthcheck_probe(
            host=probe_host,
            port=probe_port,
            timeout=max(0.1, float(args.timeout)),
            endpoint=args.endpoint,
        )
        return 0 if healthy else 1

    if args.subcommand == "profile-check":
        try:
            profile = get_profile(args.profile)
        except PermissionProfileError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        report = {
            "schema": "code_mower.githubAppProfileCheck.v1",
            "profile": profile.to_dict(),
            "addendum": dict(DB_FREE_PR_OPS_ADDENDUM if profile.name == "active_pr_ops" else DB_FREE_POST_BOUNDED_STATUS_ADDENDUM),
        }
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(f"profile: {profile.name} (mutations_enabled={profile.mutations_enabled})")
            print(f"required_permissions: {dict(profile.required_permissions)}")
            print(f"allowed_mutations: {sorted(profile.allowed_mutations)}")
            print(f"allows_merge: {profile.allows_merge}")
        return 0

    if args.subcommand == "reconcile":
        if not args.once:
            print(
                "error: reconcile requires --once for deterministic single-shot execution "
                "(use 'serve' for resident polling + webhooks)",
                file=sys.stderr,
            )
            return 2
        created_reconciler: Reconciler | None = None
        try:
            if reconciler is None:
                created_reconciler = _build_reconciler_from_args(args, env=source)
            active_reconciler = reconciler or created_reconciler
            assert active_reconciler is not None
            report = active_reconciler.poll_once(repos=args.repo, force=args.force)
        except (
            GitHubAppAuthError,
            PermissionProfileError,
            RepositoryNotAllowedError,
            TaskDispatchError,
            ValueError,
        ) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        finally:
            if created_reconciler is not None:
                created_reconciler.close(flush_debounce=False, timeout=5.0)

        payload = report.to_dict()
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(
                f"github-app reconcile --once: profile={report.profile} "
                f"repos={len(report.repositories)} halted={report.halted}"
            )
            for repo_res in report.repositories:
                for pr_res in repo_res.pr_results:
                    verdict = pr_res.verdict
                    if (
                        verdict is not None
                        and verdict.pr_budget is not None
                        and verdict.pr_budget.get("within_budget") is False
                        and verdict.pr_budget_summary
                    ):
                        summary_lines = verdict.pr_budget_summary.splitlines()
                        print(f"advisory: {pr_res.repo}#{pr_res.pr_number}: {summary_lines[0]}")
                        for extra_line in summary_lines[1:]:
                            print(f"  {extra_line}")
            if report.owner_action is not None:
                print(f"owner_action: {report.owner_action.owner_action}", file=sys.stderr)
        if report.halted:
            return 2
        if _report_is_incomplete(report, include_deferred=True, include_quarantined=True):
            return 1
        return 0

    if args.subcommand == "serve":
        secret = (args.webhook_secret or source.get(ENV_WEBHOOK_SIGNING_KEY, "")).strip()
        if not secret:
            print(
                f"error: missing webhook secret; set {ENV_WEBHOOK_SIGNING_KEY} or pass --webhook-secret",
                file=sys.stderr,
            )
            return 2
        raw_poll_interval = (
            str(args.poll_interval_seconds)
            if args.poll_interval_seconds is not None
            else source.get(ENV_POLL_INTERVAL, "120")
        )
        try:
            poll_interval = int(raw_poll_interval.strip())
        except ValueError:
            print(
                f"error: invalid {ENV_POLL_INTERVAL}; expected an integer >= 10",
                file=sys.stderr,
            )
            return 2
        if poll_interval < 10:
            print("error: --poll-interval-seconds must be >= 10", file=sys.stderr)
            return 2
        state_store: GateStateStore | None = None
        try:
            policy_parity.assert_no_removed_repo_policy_env(source)
            state_db_path, worker_token = source.get(ENV_GATE_STATE_DB, "").strip() or None, source.get(ENV_WORKER_TOKEN, "").strip() or None
            gate_s2s_secret = source.get(ENV_GATE_S2S_SECRET, "").strip() or None
            audit_verdict_secret = source.get(ENV_AUDIT_VERDICT_SECRET, "").strip() or None
            if audit_verdict_secret and (on_audit_verdict is None or audit_dispatch_ledger is None):
                raise ValueError(f"{ENV_AUDIT_VERDICT_SECRET} requires both on_audit_verdict and audit_dispatch_ledger")
            serve_host = resolve_serve_host(args.host, env=source)
            serve_port = resolve_serve_port(args.port, env=source)
            state_store = GateStateStore(state_db_path) if state_db_path else None
            active_reconciler = reconciler or _build_reconciler_from_args(
                args,
                env=source,
                webhook_secret=secret,
                async_webhooks=True,
                state_store=state_store,
            )
            private_auto_read_enabled = getattr(active_reconciler.client, "allow_private_policy_read", False) is True
            if state_store is not None:
                try: state_store.purge_corrupt_auto_read_policies()  # noqa: E701
                except (GateStateStoreError, sqlite3.Error): pass  # noqa: E701
                if private_auto_read_enabled:
                    pinned_repos = set(getattr(active_reconciler, "_pinned_policy_repos", ()))
                    migrated_repos = [
                        r for r in active_reconciler.client.allowlist.repositories if r not in pinned_repos
                    ]
                    purged_legacy = state_store.purge_legacy_policy_sync_policies(
                        migrated_repos,
                        exclude_repos=pinned_repos,
                    )
                    if purged_legacy:
                        print(
                            f"warning: purged {purged_legacy} retired /policy-sync SQLite policy row(s) because {ENV_ALLOW_POLICY_AUTO_READ}=1 is enabled",
                            file=sys.stderr,
                        )
                if active_reconciler.state_store is None:
                    active_reconciler.attach_state_store(state_store)
            trusted_verdict_lanes = _parse_csv_or_repeated(None, source[ENV_AUDIT_VERDICT_TRUSTED_LANES]) if ENV_AUDIT_VERDICT_TRUSTED_LANES in source else None
            effective_on_verdict = worker_api.wire_state_store(active_reconciler, state_store, on_audit_verdict, enable_dispatch=bool(worker_token), trusted_lanes=trusted_verdict_lanes or DEFAULT_AUDIT_VERDICT_TRUSTED_LANES) if state_store is not None else on_audit_verdict
        except (
            GateStateStoreError,
            sqlite3.Error,
            GitHubAppAuthError,
            PermissionProfileError,
            RepositoryNotAllowedError,
            TaskDispatchError,
            ValueError,
            OSError,
        ) as exc:
            if state_store is not None: state_store.close()  # noqa: E701
            print(f"error: {exc}", file=sys.stderr)
            return 2

        stop_event, poll_status = threading.Event(), BackgroundPollStatus()
        effective_s2s_secret = gate_s2s_secret if (state_store is not None or active_reconciler.state_store is not None) else None
        server_kwargs = {k: v for k, v in (("state_store", state_store), ("worker_token", worker_token), ("gate_s2s_secret", effective_s2s_secret)) if v is not None}
        try:
            server = create_webhook_http_server(
                active_reconciler,
                host=serve_host,
                port=serve_port,
                poll_status=poll_status,
                audit_verdict_secret=audit_verdict_secret,
                on_audit_verdict=effective_on_verdict,
                audit_dispatch_ledger=audit_dispatch_ledger,
                audit_verdict_trusted_lanes=trusted_verdict_lanes,
                **server_kwargs,
            )
        except (OSError, ValueError) as exc:
            if reconciler is None:
                active_reconciler.close(flush_debounce=False)
                if isinstance(active_reconciler.dispatcher, QueuedTaskDispatcher):
                    active_reconciler.dispatcher.close(timeout=1.0)
            if state_store is not None:
                state_store.close()
            print(
                f"error: {exc}" if isinstance(exc, ValueError) else
                f"error: failed to bind webhook server on {serve_host}:{serve_port}: {exc}",
                file=sys.stderr,
            )
            return 2

        bound_host = _format_bound_host(server.server_address)
        bound_port = int(server.server_address[1])
        healthcheck_state_path = resolve_healthcheck_state_path(source, pid=os.getpid())
        _write_healthcheck_state(
            healthcheck_state_path,
            pid=os.getpid(),
            host=bound_host,
            port=bound_port,
        )

        def _poll_loop() -> None:
            while not stop_event.is_set():
                run_background_poll_cycle(active_reconciler, poll_status)
                recommended = active_reconciler.recommended_poll_interval_seconds(poll_interval)
                stop_event.wait(poll_status.next_retry_delay_seconds(poll_interval, rate_limit_interval_seconds=recommended))

        poller = threading.Thread(target=_poll_loop, name="github-app-poller", daemon=True)
        poller.start()

        sigterm = getattr(signal, "SIGTERM", None)
        previous_sigterm_handler: Any = None
        installed_sigterm_handler = False
        shutdown_dispatched = threading.Event()

        def _shutdown_server() -> None:
            shutdown_fn = getattr(server, "shutdown", None)
            if callable(shutdown_fn):
                try:
                    shutdown_fn()
                except Exception:
                    pass

        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            stop_event.set()
            if not shutdown_dispatched.is_set():
                shutdown_dispatched.set()
                threading.Thread(
                    target=_shutdown_server,
                    name="github-app-sigterm-shutdown",
                    daemon=True,
                ).start()

        if sigterm is not None and threading.current_thread() is threading.main_thread():
            try:
                previous_sigterm_handler = signal.signal(sigterm, _handle_sigterm)
                installed_sigterm_handler = True
            except (ValueError, OSError):
                installed_sigterm_handler = False

        try:
            if not stop_event.is_set():
                server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if installed_sigterm_handler and sigterm is not None:
                try:
                    signal.signal(sigterm, previous_sigterm_handler)
                except (ValueError, OSError):
                    pass
            stop_event.set()
            _cleanup_healthcheck_state(healthcheck_state_path, pid=os.getpid())
            server.server_close()
            active_reconciler.close(flush_debounce=True, close_gate_events=False)
            if isinstance(active_reconciler.dispatcher, QueuedTaskDispatcher):
                active_reconciler.dispatcher.close(timeout=5.0, drain=True)
            if active_reconciler.gate_event_emitter is not None:
                active_reconciler.gate_event_emitter.close(timeout=5.0)
            if state_store is not None:
                state_store.close()
        return 0

    return 2
