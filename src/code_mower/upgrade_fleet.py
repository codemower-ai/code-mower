"""Connection and Cloud Gate readiness helpers for `code-mower upgrade --fleet` (Issue #1458)."""
from __future__ import annotations

import http.client
import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib import error as urlerror, request as urlrequest

from . import doctor_fleet, runners, self_update, worker, worker_drain, worker_service, worker_upgrade

SCHEMA_VERSION = "code_mower.upgrade_fleet.v1"
DEFAULT_CLOUD_GATE_TIMEOUT_SECONDS = 180.0
CLOUD_GATE_REMEDIATION = (
    "Cloud Gate builds from docker/gate.Dockerfile; deploy the target release via Railway "
    "GitHub auto-deploy or `railway up` from a clean release checkout, or pass --skip-cloud-gate."
)
HttpGetFn = Callable[[str, Mapping[str, str], float], tuple[int | None, bytes, str | None]]


@dataclass(frozen=True)
class FleetConnection:
    """Validated control-plane URL and worker credential resolved in a single read."""

    gate_url: str | None
    worker_cp_url: str | None
    worker_token: str | None = field(default=None, repr=False)


def _env_secret_values(env: Mapping[str, str]) -> tuple[str, ...]:
    vals = (env.get(worker.WORKER_TOKEN_ENV_KEY), os.environ.get(worker.WORKER_TOKEN_ENV_KEY))
    return tuple(dict.fromkeys(v for v in vals if isinstance(v, str) and v))


def resolve_fleet_connection(
    *, cloud_gate_url: str | None, cfg: Mapping[str, Any], fleet_config: Path | None,
    env_file: str | Path | None, ssh_host: str | None, allow_insecure_localhost: bool,
    skip_cloud_gate: bool, skip_worker: bool, require_worker_token: bool,
    env: Mapping[str, str], home: Path | None,
) -> FleetConnection:
    """Resolve Cloud Gate URL and worker credentials atomically without re-reading worker.env."""
    if skip_cloud_gate and skip_worker:
        return FleetConnection(gate_url=None, worker_cp_url=None, worker_token=None)
    env_secrets = list(_env_secret_values(env))
    env_token = str(env.get(worker.WORKER_TOKEN_ENV_KEY) or "").strip() or None
    cp_ssh = ssh_host if not skip_worker else None
    try:
        cli_url: str | None = None
        if cloud_gate_url is not None:
            if not isinstance(cloud_gate_url, str) or not cloud_gate_url.strip():
                raise ValueError("--cloud-gate-url must not be empty")
            cli_url = cloud_gate_url.strip()
        cfg_url = str(cfg.get("cloud_gate_url") or "").strip() or None
        if fleet_config is not None and cli_url is None and cfg_url is None and env_file is None:
            if not skip_cloud_gate:
                raise ValueError("cloud_gate_url is required for Cloud Gate verification (set in fleet.json, pass --cloud-gate-url, or pass --skip-cloud-gate)")
            if not skip_worker:
                raise ValueError("control-plane URL is required in selected --fleet-config for worker upgrade (pass --cloud-gate-url or --env-file)")
        env_gate_url = None if fleet_config is not None else (
            str(env.get("CODE_MOWER_CLOUD_GATE_URL") or "").strip()
            or str(env.get(worker.CONTROL_PLANE_URL_ENV_KEY) or "").strip()
            or None
        )
        need_file_token = require_worker_token and not skip_worker and (env_file is not None or env_token is None)
        explicit_non_file_url = cli_url or (cfg_url if fleet_config is not None else (None if env_file is not None else (env_gate_url or cfg_url)))
        check_default_env = not skip_worker and explicit_non_file_url is None and env_file is None and fleet_config is None
        target_env: Path | None = None
        if env_file is not None and (need_file_token or explicit_non_file_url is None):
            raw_ef_str = os.fspath(env_file)
            target_env = runners._expand_path(env_file, home=(worker_service._home(home, env) if raw_ef_str.startswith("~") else None))
        elif env_file is None and (need_file_token or check_default_env):
            target_env = worker_service._home(home, env) / worker.DEFAULT_WORKER_ENV_REL
        need_file_url = explicit_non_file_url is None and (
            env_file is not None or (check_default_env and target_env is not None and os.path.lexists(target_env))
        )
        file_url: str | None = None
        file_token: str | None = None
        if need_file_token or need_file_url:
            assert target_env is not None
            parsed = worker.load_worker_env(target_env, env={}, require_token=need_file_token)
            if isinstance(raw_ftok := parsed.get(worker.WORKER_TOKEN_ENV_KEY), str) and raw_ftok:
                env_secrets.append(raw_ftok)
            declared = [
                worker_upgrade._validate_cp_url(raw_u, ssh_host=cp_ssh, allow_insecure_localhost=allow_insecure_localhost)
                for key in (worker.CONTROL_PLANE_URL_ENV_KEY, worker_service.CLOUD_GATE_URL_ENV_KEY)
                if (raw_u := str(parsed.get(key) or "").strip())
            ]
            if len(set(declared)) > 1:
                raise ValueError("worker env file declares conflicting control-plane URLs")
            file_url = declared[0] if declared else None
            if need_file_token:
                file_token = worker._validate_secret_token(parsed[worker.WORKER_TOKEN_ENV_KEY], worker.WORKER_TOKEN_ENV_KEY)

        if cli_url is not None:
            raw_gate = cli_url
        elif fleet_config is not None:
            raw_gate = cfg_url or (file_url if env_file is not None else None)
        elif env_file is not None:
            raw_gate = file_url
        else:
            raw_gate = env_gate_url or cfg_url or file_url

        norm_gate_url = worker_upgrade._validate_cp_url(raw_gate, ssh_host=cp_ssh, allow_insecure_localhost=allow_insecure_localhost) if raw_gate is not None else None
        if not skip_cloud_gate and norm_gate_url is None:
            raise ValueError("cloud_gate_url is required for Cloud Gate verification (set in fleet.json, pass --cloud-gate-url, or pass --skip-cloud-gate)")
        if not skip_worker and norm_gate_url is None and fleet_config is not None:
            raise ValueError("control-plane URL is required in selected --fleet-config for worker upgrade (pass --cloud-gate-url or --env-file)")
        if not skip_worker and require_worker_token and norm_gate_url is None:
            raise ValueError("control-plane URL is required for worker upgrade (set CODE_MOWER_CONTROL_PLANE_URL, pass --cloud-gate-url, or pass --env-file)")

        resolved_token: str | None = None
        if require_worker_token and not skip_worker:
            if need_file_token:
                if (file_url is not None and file_url != norm_gate_url) or (file_url is None and not (env_file is not None and cli_url is not None)):
                    raise ValueError("worker env file does not match selected control-plane URL; pass matching --env-file or set CODE_MOWER_WORKER_TOKEN")
                resolved_token = file_token
            else:
                env_declared = [
                    worker_upgrade._validate_cp_url(raw_u, ssh_host=cp_ssh, allow_insecure_localhost=allow_insecure_localhost)
                    for key in (worker.CONTROL_PLANE_URL_ENV_KEY, worker_service.CLOUD_GATE_URL_ENV_KEY)
                    if (raw_u := str(env.get(key) or "").strip())
                ]
                if not env_declared or len(set(env_declared)) > 1 or any(u != norm_gate_url for u in env_declared):
                    raise ValueError("ambient CODE_MOWER_WORKER_TOKEN must be bound to the selected control-plane URL (set matching CODE_MOWER_CONTROL_PLANE_URL / CODE_MOWER_CLOUD_GATE_URL, or pass --env-file)")
                resolved_token = worker._validate_secret_token(env_token, worker.WORKER_TOKEN_ENV_KEY)
        return FleetConnection(gate_url=norm_gate_url, worker_cp_url=(norm_gate_url if not skip_worker else None), worker_token=resolved_token)
    except (ValueError, runners.RunnerError, worker.WorkerError, worker_drain.WorkerDrainError, worker_service.WorkerServiceError) as exc:
        msg = worker_upgrade._scrub(str(exc), *env_secrets)
        if isinstance(exc, worker_drain.WorkerDrainError):
            raise type(exc)(msg, status_code=exc.status_code) from None
        raise type(exc)(msg) from None


def _strict_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate JSON key")
        out[k] = v
    return out


def _sanitize_remote_text(val: object, *, fallback: str = "", extra_secrets: Sequence[str | None] = ()) -> str:
    all_secrets = (*_env_secret_values(os.environ), *extra_secrets)
    scrubbed = worker_upgrade._scrub(str(val or ""), *all_secrets)
    clean = " ".join("".join(ch if (32 <= ord(ch) < 127) else " " for ch in scrubbed).split())[:64]
    return worker_upgrade._scrub(clean or fallback, *all_secrets)


def verify_control_plane_readyz(
    url: str, *, target_version: str, allow_insecure_localhost: bool = False,
    timeout_seconds: float = DEFAULT_CLOUD_GATE_TIMEOUT_SECONDS,
    poll_interval: float = worker_drain.DEFAULT_POLL_INTERVAL_SECONDS,
    redact_secrets: Sequence[str | None] = (),
    http_get: HttpGetFn | None = None, sleep: Callable[[float], Any] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Poll Cloud Gate `/readyz` until healthy at `target_version` within a strict deadline."""
    norm_url = worker_upgrade._validate_cp_url(url, ssh_host=None, allow_insecure_localhost=allow_insecure_localhost)
    all_secrets = (*_env_secret_values(os.environ), *redact_secrets)
    safe_url = worker_upgrade._scrub(norm_url, *all_secrets)
    valid_ver = self_update.validate_version(target_version)
    valid_timeout = worker_drain._validate_timeout(timeout_seconds, "cloud_gate_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
    valid_poll = worker_drain._validate_timeout(poll_interval, "poll_interval", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
    target_parsed = self_update._parse_version(valid_ver)
    deadline, polls, last_err = float(monotonic()) + valid_timeout, 0, "Cloud Gate /readyz did not converge"

    def _default_get(u: str, headers: Mapping[str, str], timeout: float) -> tuple[int | None, bytes, str | None]:
        now_req = float(monotonic())
        if (rem_req := deadline - now_req) <= 0:
            return None, b"", "cloud_gate_timeout exceeded"
        req_dl = min(deadline, now_req + timeout)
        req = urlrequest.Request(u, method="GET")
        for k, v in headers.items():
            req.add_header(k, v)
        opener = worker_drain._build_deadline_opener(req_dl, monotonic, disable_proxies=norm_url.lower().startswith("http://"))
        try:
            with opener.open(req, timeout=min(timeout, rem_req)) as resp:
                code_r = int(getattr(resp, "status", 200))
                body_r = worker_drain._read_response_body(resp, context="/readyz", deadline=req_dl, monotonic=monotonic)
        except urlerror.HTTPError as exc:
            code_r = int(exc.code)
            with suppress(Exception):
                exc.close()
            return code_r, b"", None
        except (worker.WorkerControlPlaneError, worker_drain.WorkerDrainError, urlerror.URLError, http.client.HTTPException, OSError, TimeoutError, ValueError, TypeError, UnicodeError) as exc:
            return getattr(exc, "status_code", None), b"", type(exc).__name__
        return code_r, body_r, None

    eff_get = _default_get if http_get is None else http_get
    while (rem := deadline - float(monotonic())) > 0:
        polls += 1
        try:
            code, raw, err = eff_get(f"{norm_url}/readyz", {"Accept": "application/json"}, min(15.0, rem))
        except (worker.WorkerControlPlaneError, worker_drain.WorkerDrainError, urlerror.URLError, http.client.HTTPException, OSError, TimeoutError, ValueError, TypeError, UnicodeError) as exc:
            code, raw, err = getattr(exc, "status_code", None), b"", type(exc).__name__
        if float(monotonic()) > deadline:
            last_err = f"/readyz timed out waiting for v{valid_ver}"
            break
        if err is not None:
            last_err = f"/readyz unreachable ({_sanitize_remote_text(err, fallback='error', extra_secrets=redact_secrets)})"
        elif code != 200:
            last_err = f"/readyz returned HTTP {code}"
        else:
            try:
                parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_json_pairs, parse_constant=lambda _c: (_ for _ in ()).throw(ValueError("invalid JSON constant")))
            except (UnicodeDecodeError, ValueError, RecursionError):
                parsed = None
            if not isinstance(parsed, Mapping) or parsed.get("schema") != doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA:
                last_err = "/readyz returned invalid Cloud Gate health payload"
            elif str(parsed.get("status") or "").strip().lower() != "ok" or parsed.get("owner_action"):
                last_err = f"/readyz unhealthy (status={_sanitize_remote_text(parsed.get('status'), fallback='unhealthy', extra_secrets=redact_secrets)})"
            elif not isinstance(obs := parsed.get("version"), str) or not obs.strip():
                last_err = "/readyz did not report a Cloud Gate version"
            else:
                try:
                    obs_norm = self_update.validate_version(obs.strip())
                except ValueError:
                    last_err = f"/readyz reported invalid version {_sanitize_remote_text(obs, fallback='invalid', extra_secrets=redact_secrets)!r}"
                else:
                    if self_update._parse_version(obs_norm) == target_parsed:
                        if float(monotonic()) > deadline:
                            last_err = f"/readyz timed out waiting for v{valid_ver}"
                            break
                        return {"step": "cloud_gate", "ok": True, "status": "verified", "mode": "verify_only", "url": safe_url, "version": obs_norm, "polls": polls}
                    last_err = f"/readyz is on v{obs_norm} (waiting for v{valid_ver})"
        if (rem_s := deadline - float(monotonic())) <= 0:
            break
        sleep(min(valid_poll, rem_s))
    return {"step": "cloud_gate", "ok": False, "status": "error", "mode": "verify_only", "url": safe_url, "target_version": valid_ver, "polls": polls, "error": worker_upgrade._scrub(last_err, *all_secrets), "remediation": CLOUD_GATE_REMEDIATION}
