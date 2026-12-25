"""Connection and Cloud Gate readiness helpers for `code-mower upgrade --fleet` (Issue #1458)."""
from __future__ import annotations

import http.client
import io
import json
import math
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib import error as urlerror, request as urlrequest

from . import __version__, doctor_fleet, runners, self_update, worker, worker_drain, worker_service, worker_upgrade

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
        if not skip_worker and norm_gate_url is None:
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
        raise _scrub_exc(exc, env_secrets) from None


def _strict_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate JSON key")
        out[k] = v
    return out


_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _strip_ctrl(val: object) -> str:
    no_ansi = _ANSI_CSI_RE.sub(" ", str(val or ""))
    return " ".join("".join(ch if (32 <= ord(ch) < 127) else " " for ch in no_ansi).split())


def _scrub_exc(exc: Exception, secrets: Sequence[str | None]) -> Exception:
    msg = worker_upgrade._scrub(str(exc), *secrets)
    if isinstance(exc, worker_drain.WorkerDrainError):
        return type(exc)(msg, status_code=exc.status_code)
    try:
        return type(exc)(msg)
    except TypeError:
        return ValueError(msg)


def _sanitize_remote_text(val: object, *, fallback: str = "", extra_secrets: Sequence[str | None] = ()) -> str:
    all_secrets = (*_env_secret_values(os.environ), *extra_secrets)
    clean = _strip_ctrl(worker_upgrade._scrub(str(val or ""), *all_secrets))[:64]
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


_SUBPROCESS_DOCTOR_SCRIPT = (
    "import inspect, json, sys; from pathlib import Path; from code_mower import __version__, doctor_fleet, self_update; "
    "c = json.loads(sys.stdin.read()); "
    "sys.exit((print(json.dumps({'cli_version': __version__, 'version_mismatch': True}, sort_keys=True)), 0)[1]) "
    "if c.get('verify_cli_version', True) and self_update._parse_version(__version__) != self_update._parse_version(c['target_version']) else None; "
    "params = inspect.signature(doctor_fleet.run_fleet_doctor).parameters; "
    "kw = {'worker_host': c['worker_host']} if c['worker_host'] is not None else {'skip_worker': True}; "
    "next(iter(kw)) in params or (_ for _ in ()).throw(ValueError('installed doctor_fleet does not support isolated worker verification')); "
    "r = doctor_fleet.run_fleet_doctor(fleet_repos=c['fleet_repos'], fleet_config=Path(c['fleet_config']) if c['fleet_config'] else None, "
    "cloud_gate_url=c['cloud_gate_url'], target_version=c['target_version'], skip_smoke=bool(c['skip_smoke']), "
    "home=Path(c['home']) if c['home'] else None, **kw); "
    "print(json.dumps({**r.as_dict(), 'cli_version': __version__}, sort_keys=True))"
)
_PY_ENV_OVERRIDE_KEYS = frozenset({"PYTHONPATH", "PYTHONHOME", "PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__", worker.WORKER_TOKEN_ENV_KEY})
_FLEET_CONFIG_OVERRIDE_ENV_KEYS = frozenset({"CODE_MOWER_CLOUD_GATE_URL", worker.CONTROL_PLANE_URL_ENV_KEY, "CODE_MOWER_FLEET_RUNNERS_HOST", "CODE_MOWER_FLEET_REPOS", "CODE_MOWER_GATE_APP_SLUG"})


@dataclass(frozen=True)
class FleetTargetConfig:
    """Validated fleet config, repo list, and worker host target (decoupled from legacy runners_host)."""

    cfg: dict[str, Any]
    repos: list[str] | None
    raw_host: str | None
    ssh_host: str | None
    host_label: str


def _resolve_fleet_target_config(
    *, fleet_config: Path | None, worker_host: str | None, skip_doctor: bool,
    env: Mapping[str, str], home: Path | None,
) -> FleetTargetConfig:
    """Load and validate fleet.json repos and worker host targets (decoupled from legacy runners_host)."""
    cfg, cfg_err = doctor_fleet._load_fleet_config(fleet_config=fleet_config, env=env, home=home)
    if cfg_err is not None:
        raise ValueError(cfg_err.message)
    if skip_doctor:
        valid_repos: list[str] | None = None
    elif fleet_config is not None:
        valid_repos = doctor_fleet._parse_repo_list(cfg.get("repos")) if "repos" in cfg else None
    elif "CODE_MOWER_FLEET_REPOS" in env:
        valid_repos = doctor_fleet._parse_repo_list(str(env.get("CODE_MOWER_FLEET_REPOS") or "").strip())
    elif "repos" in cfg:
        valid_repos = doctor_fleet._parse_repo_list(cfg.get("repos"))
    else:
        valid_repos = None

    def _checked_host(val: object, label: str) -> str:
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"{label} must be a non-empty string")
        return val.strip()

    cfg_hosts = [_checked_host(cfg[k], f"fleet.json {k}") for k in ("worker_host", "host") if k in cfg and cfg[k] is not None]
    if len(set(cfg_hosts)) > 1:
        raise ValueError("fleet.json declares conflicting host keys")
    raw_host: str | None = _checked_host(worker_host, "--worker-host") if worker_host is not None else (cfg_hosts[0] if cfg_hosts else None)
    ssh_host = None if (raw_host is None or raw_host == "local") else runners.validate_host(raw_host)
    return FleetTargetConfig(cfg=cfg, repos=valid_repos, raw_host=raw_host, ssh_host=ssh_host, host_label=(ssh_host or "local"))


def _local_worker_active_error(
    *, ssh_host: str | None, worker_status_fn: Callable[..., dict[str, Any]] | None,
    runner: worker_upgrade.RunFn, safe_env: Mapping[str, str], home: Path | None,
) -> str | None:
    use_injected = ssh_host is None and worker_status_fn is not None
    if sys.platform != "darwin" and not use_injected:
        return None
    probe = worker_status_fn if use_injected else worker_service.run_worker_service_status
    try:
        st = probe(host=None, check_control_plane=False, run=runner, env=safe_env, home=home)  # type: ignore[misc]
    except Exception as exc:
        return worker_upgrade._scrub(f"unable to verify local worker state before local CLI upgrade: {exc}", *_env_secret_values(safe_env))
    if not isinstance(st, Mapping):
        return "unable to verify local worker state before local CLI upgrade"
    if st.get("running") is True or st.get("loaded") is True:
        return "local LaunchAgent worker is loaded/running; refusing to mutate local CLI environment without draining it first (omit --skip-worker and target --worker-host local, or stop the local worker first)"
    issues = st.get("issues", ())
    valid_issues = isinstance(issues, Sequence) and not isinstance(issues, (str, bytes))
    probe_ok = (
        st.get("ok") is not False
        and st.get("loaded") is False
        and st.get("running") is False
        and (st.get("launchctl_checked", True) is True if use_injected else st.get("launchctl_checked") is True)
        and valid_issues
        and not any("launchctl print failed" in str(i) for i in issues)
    )
    if not probe_ok:
        return "unable to verify local LaunchAgent worker state before local CLI upgrade"
    return None


def _run_installed_cli_doctor(
    *, cli_python: str | Path | None, fleet_config: Path | None, cloud_gate_url: str | None, worker_host: str | None,
    target_version: str, skip_smoke: bool, doc_env: Mapping[str, str], home: Path | None, runner: worker_upgrade.RunFn,
    fleet_repos: Sequence[str] | None = None, timeout: float = 600.0, verify_cli_version: bool = True,
) -> dict[str, Any]:
    """Run `doctor_fleet.run_fleet_doctor` in a subprocess of the newly installed CLI after verifying its version.

    Callers verifying a local worker upgrade must pass `worker_host="local"` (from `FleetTargetConfig.host_label`);
    `worker_host=None` passes `skip_worker=True` so skipped workers never fall back to legacy `runners_host`.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("doctor subprocess timeout must be a positive finite number")
    valid_target = self_update.validate_version(target_version)
    valid_repos = doctor_fleet._parse_repo_list(fleet_repos) if fleet_repos is not None else None
    norm_wh = None if worker_host is None else ("local" if worker_host.strip() == "local" else runners.validate_host(worker_host.strip()))
    py_exe = str(cli_python) if cli_python is not None else self_update.detect_installation().executable
    secrets = _env_secret_values(doc_env)
    strip_keys = _PY_ENV_OVERRIDE_KEYS | (_FLEET_CONFIG_OVERRIDE_ENV_KEYS if fleet_config is not None else frozenset())
    sub_env = {k: v for k, v in doc_env.items() if k not in strip_keys}
    payload = json.dumps({"fleet_repos": valid_repos, "fleet_config": str(fleet_config) if fleet_config is not None else None, "cloud_gate_url": cloud_gate_url, "worker_host": norm_wh, "target_version": valid_target, "skip_smoke": skip_smoke, "home": str(home) if home is not None else None, "verify_cli_version": verify_cli_version})
    try:
        proc = runner([py_exe, "-P", "-c", _SUBPROCESS_DOCTOR_SCRIPT], input=payload, shell=False, capture_output=True, text=True, check=False, timeout=float(timeout), env=sub_env)
    except Exception as exc:
        raise RuntimeError(worker_upgrade._scrub(str(exc), *secrets) or type(exc).__name__) from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[-1] if detail else f"doctor subprocess exited with code {proc.returncode}"
        raise RuntimeError(worker_upgrade._scrub(msg, *secrets))
    parsed = json.loads(proc.stdout or "", object_pairs_hook=_strict_json_pairs, parse_constant=lambda _c: (_ for _ in ()).throw(ValueError("invalid JSON constant")))
    if not isinstance(parsed, Mapping):
        raise ValueError("doctor subprocess returned malformed fleet report")
    sub_ver = doctor_fleet._norm_ver(parsed.get("cli_version")) if isinstance(parsed.get("cli_version"), str) else None
    if verify_cli_version and (parsed.get("version_mismatch") or sub_ver is None or self_update._parse_version(sub_ver) != self_update._parse_version(valid_target)):
        raise ValueError(f"doctor subprocess ran code-mower {sub_ver or 'unknown'} instead of target {valid_target}")
    if not isinstance(parsed.get("summary"), Mapping) or not isinstance(parsed.get("checks"), list):
        raise ValueError("doctor subprocess returned malformed fleet report")
    return dict(parsed)


def render_fleet_upgrade_text(report: Mapping[str, Any]) -> str:
    """Render a sanitized human-readable summary of a fleet upgrade report, surfacing retained/uncertain drains."""
    lines = [
        f"Code Mower upgrade --fleet ({_strip_ctrl(report.get('mode'))})",
        f"Status: {_strip_ctrl(report.get('status'))} (target: v{_strip_ctrl(report.get('target_version'))}, worker_host: {_strip_ctrl(report.get('worker_host'))})",
        *([f"error: {_strip_ctrl(report['error'])}"] if report.get("error") else []),
    ]
    for s in report.get("steps") or ():
        if isinstance(s, Mapping):
            lines.append(f"- {_strip_ctrl(s.get('step'))}: {_strip_ctrl(s.get('status'))}{(' - ' + _strip_ctrl(s['error'])) if s.get('error') else ''}")
            if s.get("drain_retained") is True:
                lines.append("  warning: worker drain retained (resume manually once healthy)")
            if s.get("drain_uncertain") is True:
                lines.append("  warning: worker drain state uncertain (verify control-plane drain status)")
            if s.get("resume_error"):
                lines.append(f"  resume_error: {_strip_ctrl(s['resume_error'])}")
            if s.get("remediation"):
                lines.append(f"  remediation: {_strip_ctrl(s['remediation'])}")
    return "\n".join(lines) + "\n"


def _static_pypi_opener(ver: str) -> Callable[..., Any]:
    raw = json.dumps({"info": {"version": ver}, "releases": {ver: [{"url": f"https://files.pythonhosted.org/packages/code_mower-{ver}-py3-none-any.whl", "yanked": False}]}}).encode("utf-8")
    return lambda *_a, **_kw: io.BytesIO(raw)


def run_fleet_upgrade_orchestrator(
    *, apply: bool = False, version: str | None = None, fleet_config: Path | None = None, cloud_gate_url: str | None = None,
    cloud_gate_timeout: float = DEFAULT_CLOUD_GATE_TIMEOUT_SECONDS, worker_host: str | None = None,
    worker_id: str = worker_drain.GLOBAL_DRAIN_TARGET, drain_timeout: float = worker_drain.DEFAULT_WAIT_TIMEOUT_SECONDS,
    settle_timeout: float = worker_upgrade.DEFAULT_WORKER_SETTLE_TIMEOUT_SECONDS, env_file: str | Path | None = None,
    allow_insecure_localhost: bool = False, skip_local: bool = False, skip_cloud_gate: bool = False,
    skip_worker: bool = False, skip_doctor: bool = False, skip_smoke: bool = False,
    fetch_version: Callable[[], str] | None = None, self_update_fn: Callable[..., dict[str, Any]] | None = None,
    http_get: HttpGetFn | None = None, worker_status_fn: Callable[..., dict[str, Any]] | None = None,
    worker_update_fn: Callable[..., dict[str, Any]] | None = None, drain_fn: Callable[..., dict[str, Any]] | None = None,
    resume_fn: Callable[..., dict[str, Any]] | None = None, status_fn: Callable[..., dict[str, Any]] | None = None,
    doctor_fn: Callable[..., doctor_fleet.FleetReport] | None = None, cli_python: str | Path | None = None,
    run: worker_upgrade.RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None,
    sleep: Callable[[float], Any] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Orchestrate Cloud Gate verification, drained worker upgrade, local CLI update, and fleet doctor."""
    eff_env = os.environ if env is None else env
    env_secrets = _env_secret_values(eff_env)
    eff_env_token = env_secrets[0] if env_secrets else None
    safe_env = {k: v for k, v in eff_env.items() if k != worker.WORKER_TOKEN_ENV_KEY}
    runner = worker_upgrade._sanitized_runner(run, safe_env)
    explicit_ver = version is not None
    all_skipped = skip_cloud_gate and skip_worker and skip_local and skip_doctor
    try:
        if version is not None:
            valid_ver = self_update.validate_version(version)
            if not skip_local or not skip_worker:
                resolved_ver = self_update.validate_version(fetch_version() if fetch_version is not None else self_update.fetch_pypi_version(valid_ver))
                if self_update._parse_version(resolved_ver) != self_update._parse_version(valid_ver):
                    raise ValueError(f"resolved release {resolved_ver} does not match requested version {valid_ver}")
                valid_ver = resolved_ver
        elif all_skipped:
            valid_ver = self_update.validate_version(__version__)
        else:
            valid_ver = self_update.validate_version((fetch_version or self_update.fetch_pypi_version)())
        wid = worker_drain._validate_worker_id(worker_id)
        if not skip_worker and wid != worker_drain.GLOBAL_DRAIN_TARGET:
            raise ValueError(f"fleet worker upgrade requires global drain ('*'); targeted --worker-id {wid!r} is unsupported across worker restarts")
        valid_gate_timeout = worker_drain._validate_timeout(cloud_gate_timeout, "cloud_gate_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
        valid_drain_timeout = worker_drain._validate_timeout(drain_timeout, "drain_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
        valid_settle_timeout = worker_drain._validate_timeout(settle_timeout, "settle_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
        target = _resolve_fleet_target_config(fleet_config=fleet_config, worker_host=worker_host, skip_doctor=skip_doctor, env=eff_env, home=home)
        if skip_local and target.ssh_host is None and not skip_worker:
            raise ValueError("--skip-local cannot be combined with a local worker upgrade (upgrading the local worker may update a shared CLI environment; omit --skip-local or target a remote --worker-host)")
        conn = resolve_fleet_connection(
            cloud_gate_url=cloud_gate_url, cfg=target.cfg, fleet_config=fleet_config, env_file=env_file, ssh_host=target.ssh_host,
            allow_insecure_localhost=allow_insecure_localhost, skip_cloud_gate=skip_cloud_gate, skip_worker=skip_worker,
            require_worker_token=(apply and not skip_worker), env=eff_env, home=home,
        )
        if not skip_local and not explicit_ver and self_update._parse_version(__version__) > self_update._parse_version(valid_ver):
            raise ValueError(f"local CLI version {__version__} is ahead of target {valid_ver}; pass --version {valid_ver} to pin")
    except (ValueError, worker.WorkerError, worker_drain.WorkerDrainError, worker_service.WorkerServiceError, runners.RunnerError, self_update.SelfUpdateError) as exc:
        raise _scrub_exc(exc, env_secrets) from None

    def _scrub_all(msg: str) -> str:
        return worker_upgrade._scrub(msg, conn.worker_token, *env_secrets)

    def _clean_text(val: object, *, max_len: int = 256) -> str:
        return _scrub_all(_strip_ctrl(_scrub_all(str(val or "")))[:max_len])

    safe_host = _scrub_all(target.host_label)
    safe_gate_url = _scrub_all(conn.gate_url) if conn.gate_url is not None else None
    safe_cp_url = _scrub_all(conn.worker_cp_url) if conn.worker_cp_url is not None else None
    local_worker_first = target.ssh_host is None and not skip_worker
    steps: list[dict[str, Any]] = []
    failed = False

    if skip_cloud_gate:
        steps.append({"step": "cloud_gate", "ok": True, "status": "skipped", "mode": "verify_only"})
    elif not apply:
        steps.append({"step": "cloud_gate", "ok": True, "status": "planned", "mode": "verify_only", "url": safe_gate_url, "target_version": valid_ver, "timeout_seconds": valid_gate_timeout})
    else:
        cg = verify_control_plane_readyz(conn.gate_url or "", target_version=valid_ver, allow_insecure_localhost=allow_insecure_localhost, timeout_seconds=valid_gate_timeout, redact_secrets=(conn.worker_token, *env_secrets), http_get=http_get, sleep=sleep, monotonic=monotonic)
        steps.append(cg)
        failed = not cg["ok"]

    def _inst_env(extra: Mapping[str, str] | None = None, *, info: self_update.InstallInfo | None = None) -> dict[str, str]:
        inst = info if info is not None else self_update.detect_installation()
        pip_in_venv = inst.method == "pip" and self_update._cli_venv_root(inst) is not None
        base = {k: v for k, v in safe_env.items() if (k.upper() == "PYTHONUSERBASE" and not pip_in_venv) or (not k.upper().startswith(("PIP_", "PYTHON", "UV_")) and k.upper() not in {"VIRTUAL_ENV", "CONDA_PREFIX"})}
        return {**base, "PIP_CONFIG_FILE": os.devnull, "PYTHONSAFEPATH": "1", "UV_NO_CACHE": "1", "UV_NO_CONFIG": "1", **({"PIP_USER": "0", "PYTHONNOUSERSITE": "1"} if pip_in_venv else {}), **(extra or {})}

    def _local_kw(*, dry: bool, cur_ver: str | None = None, info: self_update.InstallInfo | None = None) -> dict[str, Any]:
        kw: dict[str, Any] = {"version": (valid_ver if explicit_ver else None), "dry_run": dry, "skip_runner_venv": True, "run": runner, "env": _inst_env(info=info), "home": home}
        if cur_ver is not None:
            kw["current_version"] = cur_ver
        return {**kw, "opener": _static_pypi_opener(valid_ver)} if self_update_fn is None else kw

    def _probe_live_cli(*, lock: bool = True) -> str:
        info = self_update.detect_installation()
        cli_venv = self_update._cli_venv_root(info) if lock else None
        with (runners._venv_upgrade_lock(cli_venv, timeout_seconds=30.0) if cli_venv is not None else nullcontext()):
            live = self_update._verify_installed_version(info, run=runner, env=safe_env)
        if live is None:
            raise self_update.SelfUpdateError("unable to verify installed CLI version")
        return live

    def _is_up_to_date_res(res: object) -> bool:
        if not (isinstance(res, Mapping) and res.get("ok") is True and res.get("status") == "up_to_date"):
            return False
        raw_v = res.get("new_version") or res.get("version") or res.get("after_version")
        norm_v = doctor_fleet._norm_ver(raw_v) if isinstance(raw_v, str) else None
        return norm_v is not None and self_update._parse_version(norm_v) == self_update._parse_version(valid_ver)

    local_pre_up_to_date = False

    def _run_local_step() -> None:
        nonlocal failed
        if skip_local:
            steps.append({"step": "local_cli", "ok": True, "status": "skipped"})
            return
        if failed:
            steps.append({"step": "local_cli", "ok": False, "status": "aborted"})
            return
        try:
            if apply and self_update_fn is not None and (local_pre_up_to_date or (local_worker_first and _is_up_to_date_res(self_update_fn(**_local_kw(dry=True))))):
                steps.append({"step": "local_cli", "ok": True, "status": "up_to_date", "target_version": valid_ver, "new_version": valid_ver})
                return
            cur_override: str | None = None
            if self_update_fn is None:
                live_cli = _probe_live_cli(lock=apply)
                if self_update._parse_version(live_cli) == self_update._parse_version(valid_ver):
                    steps.append({"step": "local_cli", "ok": True, "status": "up_to_date", "target_version": valid_ver, "new_version": live_cli})
                    return
                if not explicit_ver and self_update._parse_version(live_cli) > self_update._parse_version(valid_ver):
                    raise self_update.SelfUpdateError(f"local CLI on disk ({live_cli}) is ahead of target {valid_ver}; pass --version {valid_ver} to pin")
                cur_override = live_cli
            if apply:
                if loc_w_err := _local_worker_active_error(ssh_host=target.ssh_host, worker_status_fn=worker_status_fn, runner=runner, safe_env=safe_env, home=home):
                    raise self_update.SelfUpdateError(loc_w_err)
            loc = (self_update_fn or self_update.run_self_update)(**_local_kw(dry=not apply, cur_ver=cur_override))
            loc_ok = isinstance(loc, Mapping) and loc.get("ok") is True
            loc_err: str | None = None
            if loc_ok and apply:
                raw_obs = loc.get("new_version") or loc.get("version") or loc.get("after_version")
                norm_obs = doctor_fleet._norm_ver(raw_obs) if isinstance(raw_obs, str) else None
                if norm_obs is None or self_update._parse_version(norm_obs) != self_update._parse_version(valid_ver):
                    loc_ok = False
                    loc_err = _scrub_all(f"local CLI resolved to version {norm_obs or 'unknown'} instead of target {valid_ver}")
            elif not loc_ok:
                loc_err = _scrub_all(str((loc.get("error") if isinstance(loc, Mapping) else None) or "local CLI upgrade failed"))
            loc_status = ("planned" if not apply else _scrub_all(str(loc.get("status") or "updated"))) if loc_ok else "error"
            steps.append({"step": "local_cli", "ok": loc_ok, "status": loc_status, "target_version": valid_ver, **({"error": loc_err} if loc_err else {})})
            failed = not loc_ok
        except Exception as exc:
            steps.append({"step": "local_cli", "ok": False, "status": "error", "error": _scrub_all(str(exc)) or type(exc).__name__})
            failed = True

    shared_local_worker = False

    def _run_worker_step() -> None:
        nonlocal failed
        if skip_worker:
            steps.append({"step": "worker", "ok": True, "status": "skipped"})
        elif failed:
            steps.append({"step": "worker", "ok": False, "status": "aborted"})
        elif not apply:
            steps.append({"step": "worker", "ok": True, "status": "planned", "host": safe_host, "worker_id": wid, "control_plane_url": safe_cp_url, "actions": ["drain", "self-update", "resume", "verify-convergence"]})
        else:
            try:
                cli_venv = self_update._cli_venv_root(self_update.detect_installation()) if (local_worker_first and worker_update_fn is None) else None
                with (runners._venv_upgrade_lock(cli_venv, timeout_seconds=0.0) if cli_venv is not None else nullcontext()):
                    eff_worker_update_fn = worker_update_fn
                    if local_worker_first and eff_worker_update_fn is None and shared_local_worker:
                        info = self_update.detect_installation()
                        locked_cur = self_update._verify_installed_version(info, run=runner, env=safe_env)
                        if locked_cur is None:
                            raise self_update.SelfUpdateError("unable to verify installed CLI version under upgrade lock")
                        if not explicit_ver and self_update._parse_version(locked_cur) > self_update._parse_version(valid_ver):
                            raise self_update.SelfUpdateError(f"local CLI on disk ({locked_cur}) is ahead of target {valid_ver}; pass --version {valid_ver} to pin")
                        s_cmd: list[str] | None = None
                        s_env: dict[str, str] | None = None
                        if self_update._parse_version(locked_cur) != self_update._parse_version(valid_ver):
                            locked_plan = self_update.run_self_update(**_local_kw(dry=True, cur_ver=locked_cur, info=info))
                            if not isinstance(locked_plan, Mapping) or locked_plan.get("ok") is not True:
                                raise self_update.SelfUpdateError(str((locked_plan.get("error") if isinstance(locked_plan, Mapping) else None) or "local CLI upgrade planning failed under upgrade lock"))
                            cmd = locked_plan.get("command")
                            if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) and c for c in cmd):
                                raise self_update.SelfUpdateError("local CLI upgrade planner did not return an installer command under upgrade lock")
                            s_cmd = list(cmd)
                            raw_ce = locked_plan.get("command_env")
                            s_env = {str(k): str(v) for k, v in raw_ce.items()} if isinstance(raw_ce, Mapping) else None

                        def _run_shared_cli_cmd(**_ukw: Any) -> dict[str, Any]:
                            if s_cmd is None:
                                installed = self_update._verify_installed_version(info, run=runner, env=safe_env)
                                if installed is None or self_update._parse_version(installed) != self_update._parse_version(valid_ver):
                                    return {"ok": False, "status": "error", "current_version": locked_cur, "new_version": installed, "error": f"installed version verification reported {installed or 'unknown'} instead of target {valid_ver}"}
                                return {"ok": True, "status": "up_to_date", "current_version": locked_cur, "new_version": installed}
                            proc = runner(s_cmd, shell=False, capture_output=True, text=True, check=False, timeout=self_update.INSTALLER_TIMEOUT, env=_inst_env(s_env, info=info))
                            if proc.returncode != 0:
                                detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                                return {"ok": False, "status": "error", "current_version": locked_cur, "new_version": None, "command": s_cmd, "error": f"shared CLI/worker installer failed: {detail[-1] if detail else f'exit code {proc.returncode}'}"}
                            installed = self_update._verify_installed_version(info, run=runner, env=safe_env)
                            if installed is None or self_update._parse_version(installed) != self_update._parse_version(valid_ver):
                                return {"ok": False, "status": "error", "current_version": locked_cur, "new_version": installed, "command": s_cmd, "error": f"post-install version verification reported {installed or 'unknown'} instead of target {valid_ver}"}
                            st = "up_to_date" if self_update._parse_version(installed) == self_update._parse_version(locked_cur) else "updated"
                            return {"ok": True, "status": st, "current_version": locked_cur, "new_version": installed, "command": s_cmd}

                        def _shared_worker_update(**kw: Any) -> dict[str, Any]:
                            return worker_service.run_worker_self_update(**kw, run=runner, env=safe_env, home=home, self_update_fn=_run_shared_cli_cmd)

                        eff_worker_update_fn = _shared_worker_update
                    w_res = worker_upgrade.upgrade_worker_safely(
                        cp_url=conn.worker_cp_url or "", token=conn.worker_token or "", target_version=valid_ver,
                        explicit_version=explicit_ver, ssh_host=target.ssh_host, worker_id=wid, drain_timeout=valid_drain_timeout,
                        settle_timeout=valid_settle_timeout, allow_insecure_localhost=allow_insecure_localhost,
                        env_token=eff_env_token, worker_status_fn=worker_status_fn, worker_update_fn=eff_worker_update_fn,
                        drain_fn=drain_fn, resume_fn=resume_fn, status_fn=status_fn, run=runner, env=safe_env,
                        home=home, sleep=sleep, monotonic=monotonic,
                    )
            except Exception as exc:
                w_res = {"step": "worker", "ok": False, "status": "error", "host": safe_host, "worker_id": wid, "control_plane_url": safe_cp_url, "error": _scrub_all(str(exc)) or type(exc).__name__}
            steps.append(w_res)
            failed = not w_res["ok"]

    if local_worker_first:
        if not failed and not skip_local and (apply or self_update_fn is None):
            try:
                pre_cur: str | None = None
                pre_already = False
                if self_update_fn is None:
                    pre_cur = _probe_live_cli(lock=apply)
                    if self_update._parse_version(pre_cur) == self_update._parse_version(valid_ver):
                        pre_already = True
                    elif not explicit_ver and self_update._parse_version(pre_cur) > self_update._parse_version(valid_ver):
                        raise self_update.SelfUpdateError(f"local CLI on disk ({pre_cur}) is ahead of target {valid_ver}; pass --version {valid_ver} to pin")
                need_shared_plan = not pre_already or (apply and self_update_fn is None)
                if need_shared_plan:
                    same_interp = False
                    if self_update_fn is None:
                        w_probe = worker_status_fn if worker_status_fn is not None else worker_service.run_worker_service_status
                        w_st = w_probe(host=None, check_control_plane=False, run=runner, env=safe_env, home=home)
                        d_py = w_st.get("daemon_python") if isinstance(w_st, Mapping) else None
                        cli_py = self_update.detect_installation().executable
                        same_interp = (
                            isinstance(d_py, str) and bool(d_py.strip())
                            and os.path.realpath(Path(d_py).parent) == os.path.realpath(Path(cli_py).parent)
                            and os.path.realpath(d_py) == os.path.realpath(cli_py)
                        )
                        if not same_interp and not pre_already:
                            raise self_update.SelfUpdateError("local LaunchAgent worker uses a different Python environment than the local CLI; upgrade the worker and CLI separately (stop the local worker before mutating the local CLI)")
                    if apply and self_update_fn is None and same_interp:
                        shared_local_worker = True
                    if not pre_already:
                        pre_loc = (self_update_fn or self_update.run_self_update)(**_local_kw(dry=True, cur_ver=pre_cur))
                        if not isinstance(pre_loc, Mapping) or pre_loc.get("ok") is not True:
                            raise self_update.SelfUpdateError(str((pre_loc.get("error") if isinstance(pre_loc, Mapping) else None) or "local CLI upgrade preflight failed"))
            except Exception as exc:
                steps.append({"step": "preflight", "ok": False, "status": "error", "error": _scrub_all(str(exc)) or type(exc).__name__})
                failed = True
        _run_worker_step()
        _run_local_step()
    else:
        if not failed and not skip_local and apply:
            needs_local_update = True
            if self_update_fn is None:
                try:
                    needs_local_update = self_update._parse_version(_probe_live_cli()) != self_update._parse_version(valid_ver)
                except Exception:
                    needs_local_update = True
            else:
                try:
                    pre_loc = self_update_fn(**_local_kw(dry=True))
                except Exception:
                    pre_loc = None
                if _is_up_to_date_res(pre_loc):
                    needs_local_update, local_pre_up_to_date = False, True
            if needs_local_update:
                if loc_w_err := _local_worker_active_error(ssh_host=target.ssh_host, worker_status_fn=worker_status_fn, runner=runner, safe_env=safe_env, home=home):
                    steps.append({"step": "preflight", "ok": False, "status": "error", "error": _scrub_all(loc_w_err)})
                    failed = True
        if not failed and not skip_worker and apply:
            try:
                _, pre_err = worker_upgrade.preflight_worker_host(
                    ssh_host=target.ssh_host, cp_url=conn.worker_cp_url or "", token=conn.worker_token or "", worker_id=wid,
                    target_version=valid_ver, explicit_version=explicit_ver, allow_insecure_localhost=allow_insecure_localhost,
                    check_control_plane=True, env_token=eff_env_token, worker_status_fn=worker_status_fn, status_fn=status_fn,
                    run=runner, env=safe_env, home=home, deadline=float(monotonic()) + valid_drain_timeout, monotonic=monotonic,
                )
            except Exception as exc:
                pre_err = _scrub_all(str(exc)) or type(exc).__name__
            if pre_err is not None:
                steps.append({"step": "preflight", "ok": False, "status": "error", "error": _scrub_all(pre_err)})
                failed = True
        _run_local_step()
        _run_worker_step()

    has_doc_host = not skip_worker or target.raw_host is not None
    doc_worker_host = target.host_label if has_doc_host else None
    safe_doc_worker_host = safe_host if has_doc_host else None
    if skip_doctor:
        steps.append({"step": "doctor", "ok": True, "status": "skipped"})
    elif failed:
        steps.append({"step": "doctor", "ok": False, "status": "aborted"})
    elif not apply:
        steps.append({"step": "doctor", "ok": True, "status": "planned", "worker_host": safe_doc_worker_host, "target_version": valid_ver})
    else:
        strip_keys = set(_FLEET_CONFIG_OVERRIDE_ENV_KEYS) if fleet_config is not None else set()
        if skip_cloud_gate:
            strip_keys.add("CODE_MOWER_CLOUD_GATE_URL")
        doc_env = {k: v for k, v in safe_env.items() if k not in strip_keys} if strip_keys else safe_env
        doc_gate_url = "" if skip_cloud_gate else conn.gate_url
        try:
            if doctor_fn is None:
                rep_dict = _run_installed_cli_doctor(cli_python=cli_python, fleet_config=fleet_config, cloud_gate_url=doc_gate_url, worker_host=doc_worker_host, target_version=valid_ver, skip_smoke=skip_smoke, doc_env=doc_env, home=home, runner=runner, fleet_repos=target.repos, timeout=600.0 + len(target.repos or ()) * 30.0, verify_cli_version=not skip_local)
            else:
                rep_dict = doctor_fn(fleet_repos=target.repos, fleet_config=fleet_config, cloud_gate_url=doc_gate_url, worker_host=doc_worker_host, skip_worker=(doc_worker_host is None), target_version=valid_ver, skip_smoke=skip_smoke, env=doc_env, home=home).as_dict()
            summary = rep_dict["summary"]
            failures = int(summary["failures"])
            failed_checks = [
                {"name": _clean_text(c.get("name"), max_len=96), "status": _clean_text(c.get("status") or doctor_fleet.STATUS_FAIL, max_len=32), "message": _clean_text(c.get("message")), **({"remediation": _clean_text(c["remediation"])} if c.get("remediation") else {})}
                for c in rep_dict.get("checks") or ()
                if isinstance(c, Mapping) and c.get("status") == doctor_fleet.STATUS_FAIL
            ]
            doc_ok = failures == 0 and not failed_checks and str(rep_dict.get("status") or "").strip().lower() != doctor_fleet.STATUS_FAIL
            steps.append({
                "step": "doctor", "ok": doc_ok, "status": _clean_text(rep_dict.get("status") or (doctor_fleet.STATUS_FAIL if not doc_ok else doctor_fleet.STATUS_PASS), max_len=32),
                "passed": int(summary["passed"]), "warnings": int(summary["warnings"]), "failures": max(failures, len(failed_checks)),
                **({"failed_checks": failed_checks, "error": "; ".join(f"{c['name']}: {c['message']}" for c in failed_checks)} if failed_checks else ({} if doc_ok else {"error": "fleet doctor reported failure"})),
            })
            failed = not doc_ok
        except Exception as exc:
            steps.append({"step": "doctor", "ok": False, "status": "error", "error": _scrub_all(str(exc)) or type(exc).__name__})
            failed = True

    mut_steps = [s for s in steps if s.get("step") in {"local_cli", "worker"} and s.get("status") != "skipped"]

    def _step_mutated(s: Mapping[str, Any]) -> bool:
        if s.get("step") == "worker" and isinstance(su := s.get("self_update"), Mapping):
            return su.get("status") not in {"up_to_date", "skipped", "planned"}
        return s.get("status") not in {"up_to_date", "skipped", "planned"}

    if failed:
        top_status = "error"
    elif not apply:
        top_status = "planned"
    elif any(_step_mutated(s) for s in mut_steps):
        top_status = "upgraded"
    elif mut_steps:
        top_status = "up_to_date"
    elif any(s.get("status") != "skipped" for s in steps):
        top_status = "verified"
    else:
        top_status = "skipped"
    return {
        "schema_version": SCHEMA_VERSION, "mode": "apply" if apply else "dry-run", "ok": not failed,
        "status": top_status,
        "target_version": valid_ver, "worker_host": safe_host, "cloud_gate_url": safe_gate_url or safe_cp_url, "steps": steps,
    }


run_fleet_upgrade = run_fleet_upgrade_orchestrator
