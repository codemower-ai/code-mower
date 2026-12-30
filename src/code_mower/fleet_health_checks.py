"""Cloud Gate health, GitHub App permissions, and worker fleet checks for `doctor --fleet`."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib import parse as url_parse
import re
import subprocess

from . import fleet_exec, worker, worker_service
from .doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_SKIP, STATUS_WARN, DoctorCheck
from .fleet_web_metadata import _json_or_none, _norm_ver, _vers_equal
from .github_app.profiles import PROFILES as CLOUD_GATE_PROFILES

MAX_API_PAGES = 5
_LOOPBACK_HOSTS, CLOUD_GATE_HEALTH_SCHEMA = frozenset({"localhost", "127.0.0.1", "::1"}), "code_mower.githubAppHealth.v1"
DEFAULT_GATE_APP_SLUG = "code-mower-gate"
_APP_SLUG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?\Z", re.ASCII)
_PERM_RANK = {"read": 1, "write": 2, "admin": 3}
_GATE_SCOPE_ORDER = ("issues", "statuses", "pull_requests", "checks", "metadata")

GhApiFn = Callable[..., tuple[Any | None, int | None, str | None]]
HttpProbeFn = Callable[[str, float], tuple[int | None, str, str | None]]
WorkerProbeFn = Callable[[str | None, float], Mapping[str, Any]]

def _validate_cloud_gate_url(raw: str) -> str:
    text, parts = (t := raw.strip().rstrip("/")), url_parse.urlsplit(t)
    if parts.username or parts.password or not text or any(c.isspace() or ord(c) < 32 for c in text) or parts.query or parts.fragment or not (host := (parts.hostname or "").lower()) or not (parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK_HOSTS)):
        raise ValueError("--cloud-gate-url must not contain embedded credentials" if (parts.username or parts.password) else "--cloud-gate-url must be a clean https:// (or http://localhost) base URL")
    return text

def _validate_app_slug(raw: str) -> str:
    if not isinstance(raw, str) or not _APP_SLUG_RE.fullmatch(slug := raw.strip()):
        raise ValueError("--gate-app-slug must be a valid GitHub App slug (alphanumeric and hyphens)")
    return slug

def _perm_satisfies(perms: Mapping[str, str], scope: str, needed: str) -> bool:
    return _PERM_RANK.get(perms.get(scope, ""), 0) >= _PERM_RANK[needed]

def _norm_perms(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, Mapping): return None  # noqa: E701
    return {k.lower(): v.lower() for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}

def _check_cloud_gate_app_permissions(gh_api: GhApiFn, *, app_slug: Any, profile: str | None, repos: Sequence[str], timeout: float, gh_host: str = "github.com", owner_types: Mapping[str, str] | None = None) -> DoctorCheck:
    cname = "fleet.cloud_gate.app_permissions"
    try: slug = _validate_app_slug(app_slug)  # noqa: E701
    except ValueError as exc: return DoctorCheck(cname, STATUS_FAIL, str(exc), detail={"profile": profile})  # noqa: E701
    settings_url = f"https://{gh_host}/settings/apps/{slug}/permissions"
    app_payload, _, app_err = gh_api(f"apps/{url_parse.quote(slug, safe='')}", timeout=timeout)
    app_id = app_payload.get("id") if (app_err is None and isinstance(app_payload, Mapping) and isinstance(app_payload.get("id"), int) and not isinstance(app_payload.get("id"), bool)) else None
    app_perms = _norm_perms(app_payload.get("permissions")) if (app_err is None and isinstance(app_payload, Mapping)) else None
    if app_err is None and app_perms is None: app_err = "missing permissions in app payload"  # noqa: E701
    seen_owners: dict[str, str] = {}
    for r in repos:
        if "/" in r: seen_owners.setdefault(r.split("/", 1)[0].lower(), r.split("/", 1)[0])  # noqa: E701
    org_installations: dict[str, dict[str, str]] = {}
    org_unverified: dict[str, str] = {}
    org_suspended: list[str] = []
    personal_owners: list[str] = []
    for owner_lo, owner in seen_owners.items():
        if (owner_types or {}).get(owner_lo) == "user":
            personal_owners.append(owner)
            continue
        ep = f"orgs/{url_parse.quote(owner, safe='')}/installations"
        p1, st1, e1 = gh_api(f"{ep}?per_page=100&page=1", timeout=timeout)
        if e1 is not None or not isinstance(p1, Mapping) or not isinstance(batch := p1.get("installations"), list):
            org_unverified[owner] = e1 or (f"HTTP {st1}" if st1 is not None else "unexpected API payload shape")
            continue
        insts: list[Any] | None = list(batch)
        page, truncated = 1, False
        while len(batch) == 100 and page < MAX_API_PAGES:
            page += 1
            pp, _, pe = gh_api(f"{ep}?per_page=100&page={page}", timeout=timeout)
            if pe is not None or not isinstance(pp, Mapping) or not isinstance(batch := pp.get("installations"), list):
                org_unverified[owner], insts = pe or "unexpected API payload shape", None
                break
            insts.extend(batch)
        else:
            if len(batch) == 100: truncated = True  # noqa: E701
        if insts is None: continue  # noqa: E701
        matched = next((i for i in insts if isinstance(i, Mapping) and (str(i.get("app_slug") or "").strip().lower() == slug.lower() or (app_id is not None and isinstance(i.get("app_id"), int) and not isinstance(i.get("app_id"), bool) and i.get("app_id") == app_id))), None)
        if matched is None: org_unverified[owner] = "installations list truncated" if truncated else f"app '{slug}' not installed"  # noqa: E701
        else:
            if bool(matched.get("suspended_at")): org_suspended.append(owner)  # noqa: E701
            if (ip := _norm_perms(matched.get("permissions"))) is None: org_unverified[owner] = "missing permissions in installation payload"  # noqa: E701
            else: org_installations[owner] = ip  # noqa: E701
            repo_sel = str(matched.get("repository_selection") or "").strip().lower()
            if owner not in org_unverified and repo_sel != "all":
                org_unverified[owner] = "repository_selection=selected (repo coverage not verifiable via org metadata)" if repo_sel == "selected" else "repository_selection unspecified (repo coverage not verifiable)"
    sources: list[dict[str, str]] = [*([] if app_perms is None else [app_perms]), *org_installations.values()]
    if org_suspended and not sources:
        return DoctorCheck(cname, STATUS_FAIL, f"GitHub App '{slug}' installation is suspended on org(s): {', '.join(sorted(org_suspended))}", detail={"app_slug": slug, "profile": profile, "suspended_orgs": sorted(org_suspended), **({"org_errors": org_unverified} if org_unverified else {})}, remediation=f"Unsuspend GitHub App '{slug}' in organization installation settings (https://{gh_host}/organizations/{sorted(org_suspended)[0]}/settings/installations).")
    if not sources:
        return DoctorCheck(cname, STATUS_WARN, f"could not inspect GitHub App '{slug}' permissions ({app_err or 'unavailable'})", detail={"app_slug": slug, "profile": profile, "error": app_err or "unavailable", **({"org_errors": org_unverified} if org_unverified else {})}, remediation=f"Verify --gate-app-slug or check GitHub App permissions at {settings_url}.")
    prof_key = (profile or "").strip().lower()
    req_map = CLOUD_GATE_PROFILES[prof_key].required_permissions if prof_key in CLOUD_GATE_PROFILES else CLOUD_GATE_PROFILES["active"].required_permissions
    req_pairs = tuple((s, req_map[s]) for s in _GATE_SCOPE_ORDER if s in req_map)
    effective = {s: min((src.get(s, "") for src in sources), key=lambda lvl: _PERM_RANK.get(lvl, 0)) for s in _GATE_SCOPE_ORDER}
    missing_req = [f"{s}:{n}" for s, n in req_pairs if not _perm_satisfies(effective, s, n)]
    org_lagging = {org: [f"{s}:{n}" for s, n in req_pairs if not _perm_satisfies(p, s, n)] for org, p in org_installations.items() if any(not _perm_satisfies(p, s, n) for s, n in req_pairs)}
    src_label = "app+org_installations" if (app_perms is not None and org_installations) else ("app" if app_perms is not None else "org_installations")
    detail: dict[str, Any] = {"app_slug": slug, "profile": profile, "source": src_label, "permissions": {s: effective[s] or None for s in _GATE_SCOPE_ORDER}, "missing": missing_req, **({"org_permissions": {o: {s: p.get(s) for s in _GATE_SCOPE_ORDER} for o, p in org_installations.items()}} if org_installations else {}), **({"suspended_orgs": sorted(org_suspended)} if org_suspended else {}), **({"org_errors": org_unverified} if org_unverified else {}), **({"personal_owners": personal_owners} if personal_owners else {})}
    org_note = f" (org installation lagging: {', '.join(sorted(org_lagging))})" if org_lagging else ""
    unv_note = f" (unverified org(s): {', '.join(f'{o}: {e}' for o, e in sorted(org_unverified.items()))})" if org_unverified else ""
    if org_suspended:
        miss_note = f"; also missing {', '.join(missing_req)}" if missing_req else ""
        return DoctorCheck(cname, STATUS_FAIL, f"GitHub App '{slug}' installation is suspended on org(s): {', '.join(sorted(org_suspended))}{miss_note}", detail=detail, remediation=f"Unsuspend GitHub App '{slug}' in organization installation settings (https://{gh_host}/organizations/{sorted(org_suspended)[0]}/settings/installations).")
    if missing_req:
        lbl = prof_key or "unknown"
        return DoctorCheck(cname, STATUS_FAIL, f"GitHub App '{slug}' missing required permission(s) for {lbl}: {', '.join(missing_req)}{org_note}{unv_note}", detail=detail, remediation=f"Grant {', '.join(missing_req)} in GitHub App settings ({settings_url}) and approve updated permissions on installed organizations.")
    pr_ops_missing = [s for s in ("issues", "pull_requests") if not _perm_satisfies(effective, s, "write")]
    if prof_key != "shadow" and pr_ops_missing:
        missing_pr_ops = [f"{s}:write" for s in pr_ops_missing]
        lag_i = [o for o, p in org_installations.items() if any(not _perm_satisfies(p, s, "write") for s in pr_ops_missing)]
        lag_note = f" (org installation lagging: {', '.join(sorted(lag_i))})" if lag_i else ""
        miss_csv = ", ".join(missing_pr_ops)
        cur_csv = ", ".join(f"{s}:{effective[s] or 'none'}" for s in pr_ops_missing)
        return DoctorCheck(cname, STATUS_WARN, f"GitHub App '{slug}' lacks {miss_csv} (current: {cur_csv}); {miss_csv} {'are' if len(missing_pr_ops) > 1 else 'is'} required before activating active_pr_ops{lag_note}{unv_note}", detail={**detail, "missing_for_active_pr_ops": missing_pr_ops}, remediation=f"Grant {miss_csv} in GitHub App settings ({settings_url}) and approve updated permissions on installed organizations before activating active_pr_ops.")
    if org_unverified or personal_owners:
        notes = [*([f"unverified org(s): {', '.join(f'{o}: {e}' for o, e in sorted(org_unverified.items()))}"] if org_unverified else []), *([f"personal owner(s) not verifiable via user PAT: {', '.join(personal_owners)}"] if personal_owners else [])]
        rems = [*([f"Verify org installation permissions at {settings_url}."] if org_unverified else []), *([f"Confirm personal installation acceptance at https://{gh_host}/settings/installations."] if personal_owners else [])]
        return DoctorCheck(cname, STATUS_WARN, f"GitHub App '{slug}' manifest permissions OK (profile={profile or 'unknown'}), but installation verification incomplete ({'; '.join(notes)})", detail=detail, remediation=" ".join(rems))
    granted_summary = ", ".join(f"{s}:{effective[s]}" for s, _ in req_pairs)
    return DoctorCheck(cname, STATUS_PASS, f"GitHub App '{slug}' permissions OK ({granted_summary}; profile={profile or 'unknown'})", detail=detail)

def _probe_cloud_gate_health(cloud_gate_url: str | None, *, timeout: float, offline: bool, http_probe: HttpProbeFn) -> tuple[list[DoctorCheck], str | None, bool, Mapping[str, Any] | None]:
    if not cloud_gate_url or offline: return [DoctorCheck("fleet.cloud_gate", STATUS_SKIP, "skipped Hosted Cloud Gate probe in --offline mode" if (cloud_gate_url and offline) else "skipped (pass --cloud-gate-url to probe Hosted Cloud Gate)")], None, False, None  # noqa: E701
    try: base_url = _validate_cloud_gate_url(cloud_gate_url)  # noqa: E701
    except ValueError as exc: return [DoctorCheck("fleet.cloud_gate", STATUS_FAIL, str(exc))], None, False, None  # noqa: E701
    checks: list[DoctorCheck] = []
    readyz_profile, readyz_worker_pool = None, None
    for path in ("livez", "readyz"):
        code, body, err = http_probe(url := f"{base_url}/{path}", timeout)
        parsed = _json_or_none(body)
        valid_schema = isinstance(parsed, Mapping) and parsed.get("schema") == CLOUD_GATE_HEALTH_SCHEMA
        raw_prof = parsed.get("profile") if valid_schema else None
        prof = raw_prof.strip() if isinstance(raw_prof, str) and raw_prof.strip() else None
        if path == "readyz":
            readyz_profile = prof
            if valid_schema and isinstance(wp := parsed.get("worker_pool"), Mapping): readyz_worker_pool = wp  # noqa: E701
        healthy = err is None and code == 200 and valid_schema and str(parsed.get("status") or "").strip().lower() == "ok" and not parsed.get("owner_action")
        det = {"url": url, "http_status": code, **({"profile": prof} if prof else {})}
        prof_note = f", profile={prof}" if prof else ""
        checks.append(DoctorCheck(f"fleet.cloud_gate.{path}", STATUS_PASS, f"/{path} healthy (HTTP 200{prof_note})", detail=det) if healthy else DoctorCheck(f"fleet.cloud_gate.{path}", STATUS_FAIL, f"/{path} unhealthy ({err or (f'HTTP {code}' if code != 200 else ('invalid Cloud Gate health payload' if not valid_schema else f'status={parsed.get("status") or "unhealthy"}'))}{prof_note})", detail=det))
    return checks, readyz_profile, True, readyz_worker_pool

def _check_cloud_gate(cloud_gate_url: str | None, *, timeout: float, offline: bool, http_probe: HttpProbeFn, gh_api: GhApiFn | None = None, gate_app_slug: Any = DEFAULT_GATE_APP_SLUG, repos: Sequence[str] = (), gh_host: str = "github.com", owner_types: Mapping[str, str] | None = None) -> list[DoctorCheck]:
    checks, readyz_profile, probed, _ = _probe_cloud_gate_health(cloud_gate_url, timeout=timeout, offline=offline, http_probe=http_probe)
    if probed and gh_api is not None:
        checks.append(_check_cloud_gate_app_permissions(gh_api, app_slug=gate_app_slug, profile=readyz_profile, repos=repos, timeout=timeout, gh_host=gh_host, owner_types=owner_types))
    return checks

def _check_worker_fleet(*, worker_pool: Mapping[str, Any] | None, worker_enabled: bool, runners_host: str | None, explicit_worker_host: bool = False, target_ver: str, timeout: float, offline: bool, skip_smoke: bool, worker_status_fn: WorkerProbeFn | None, worker_smoke_fn: WorkerProbeFn | None, env: Mapping[str, str], home: Path | None) -> list[DoctorCheck]:
    remote_host = None if runners_host in {None, "local"} else runners_host
    base_home = home if home is not None else (Path(h) if (h := str(env.get("HOME") or "").strip()) else None)
    has_local_plist = bool(runners_host in {None, "local"} and base_home is not None and (base_home / worker_service.DEFAULT_PLIST_REL).is_file())
    if worker_pool is None and not worker_enabled and not has_local_plist and not explicit_worker_host:
        return [DoctorCheck("fleet.worker_online", STATUS_SKIP, "skipped (worker mode not enabled)"), DoctorCheck("fleet.worker_version", STATUS_SKIP, "skipped (worker mode not enabled)")]
    invalid_host_err: str | None = None
    if remote_host is not None:
        try:
            remote_host = fleet_exec.validate_host(remote_host)
        except fleet_exec.RunnerError:
            invalid_host_err = "invalid worker_host (must be 'local' or a valid SSH host)"
    safe_env = {k: v for k, v in env.items() if k != worker.WORKER_TOKEN_ENV_KEY}
    def _safe_run(*a: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
        raw_e = kw.get("env")
        kw["env"] = dict(safe_env) if raw_e is None else {k: v for k, v in raw_e.items() if k != worker.WORKER_TOKEN_ENV_KEY}
        return subprocess.run(*a, **kw)
    out: list[DoctorCheck] = []
    if worker_pool is not None:
        raw_on = worker_pool.get("online_workers")
        workers_list = [w for w in (worker_pool.get("workers") or ()) if isinstance(w, Mapping)] if isinstance(worker_pool.get("workers"), list) else []
        online = raw_on if (isinstance(raw_on, int) and not isinstance(raw_on, bool)) else sum(1 for w in workers_list if str(w.get("status") or "").lower() == "online")
        out.append(DoctorCheck("fleet.worker_online", STATUS_PASS, f"{online} audit worker(s) online", detail={"source": "readyz", "online_workers": online}) if online >= 1 else DoctorCheck("fleet.worker_online", STATUS_FAIL, "0 audit workers online", detail={"source": "readyz", "online_workers": online}, remediation="Install or restart the worker daemon with `code-mower worker init --apply` or `code-mower worker service restart`."))
        raw_vers = worker_pool.get("versions")
        vers = [v.strip() if isinstance(v, str) and v.strip() else "" for v in (raw_vers.keys() if isinstance(raw_vers, Mapping) else raw_vers)] if isinstance(raw_vers, (list, Mapping)) else [w.get("version") if isinstance(w.get("version"), str) and w.get("version").strip() else "" for w in workers_list if str(w.get("status") or "").lower() == "online"]
        if not vers:
            out.append(DoctorCheck("fleet.worker_version", STATUS_FAIL, "no online worker versions reported", detail={"source": "readyz", "target_version": target_ver, "versions": []}))
        else:
            safe_vers = [nv if (nv := _norm_ver(v)) else "<invalid>" for v in vers]
            drifted = [sv for sv in safe_vers if sv == "<invalid>" or not _vers_equal(sv, target_ver)]
            out.append(DoctorCheck("fleet.worker_version", STATUS_FAIL, f"worker version drift vs v{target_ver}: {', '.join(drifted)}", detail={"source": "readyz", "target_version": target_ver, "versions": safe_vers, "drifted": drifted}, remediation="Run `code-mower worker self-update --apply` on the worker host.") if drifted else DoctorCheck("fleet.worker_version", STATUS_PASS, f"worker version aligned at v{target_ver}", detail={"source": "readyz", "target_version": target_ver, "versions": safe_vers}))
    if worker_pool is None or explicit_worker_host:
        if invalid_host_err is None and offline and remote_host is not None:
            out.extend([DoctorCheck("fleet.worker_host", STATUS_SKIP, f"skipped remote worker host {remote_host} in --offline mode")] if worker_pool is not None else [DoctorCheck("fleet.worker_online", STATUS_SKIP, f"skipped remote worker host {remote_host} in --offline mode"), DoctorCheck("fleet.worker_version", STATUS_SKIP, f"skipped remote worker host {remote_host} in --offline mode")])
        else:
            if invalid_host_err is not None:
                st: Mapping[str, Any] = {"ok": False, "healthy": False, "error": invalid_host_err}
            else:
                try:
                    st = worker_status_fn(remote_host, timeout) if worker_status_fn is not None else worker_service.run_worker_service_status(host=remote_host, run=_safe_run, env=safe_env, home=home)
                except (worker_service.WorkerServiceError, fleet_exec.RunnerError) as exc:
                    st = {"ok": False, "healthy": False, "error": str(exc)}
            host_lbl = "<invalid>" if invalid_host_err is not None else (remote_host or "local")
            ok_svc = st.get("ok") is True and st.get("healthy") is True and st.get("running") is True
            svc_reason = st.get("error") or "; ".join(st.get("issues") or ()) or ("runtime status unverified (running!=true)" if st.get("running") is not True else "not running")
            w_ver = _norm_ver(st.get("version")) if isinstance(st.get("version"), str) else None
            ver_ok = bool(w_ver and _vers_equal(w_ver, target_ver))
            if worker_pool is None:
                out.append(DoctorCheck("fleet.worker_online", STATUS_PASS, f"worker service healthy on {host_lbl}", detail={"source": "service_status", "host": host_lbl}) if ok_svc else DoctorCheck("fleet.worker_online", STATUS_FAIL, f"worker service unhealthy on {host_lbl}: {svc_reason}", detail={"source": "service_status", "host": host_lbl}, remediation="Run `code-mower worker service status` or `code-mower worker init --apply`."))
                out.append(DoctorCheck("fleet.worker_version", STATUS_PASS, f"worker version aligned at v{w_ver}", detail={"source": "service_status", "host": host_lbl, "version": w_ver}) if ver_ok else DoctorCheck("fleet.worker_version", STATUS_FAIL, f"worker version ({w_ver or 'unknown'}) != v{target_ver}", detail={"source": "service_status", "host": host_lbl, "version": w_ver, "target_version": target_ver}, remediation="Run `code-mower worker self-update --apply` on the worker host."))
            else:
                out.append(DoctorCheck("fleet.worker_host", STATUS_PASS, f"worker host {host_lbl} healthy at v{w_ver}", detail={"source": "service_status", "host": host_lbl, "version": w_ver}) if (ok_svc and ver_ok) else DoctorCheck("fleet.worker_host", STATUS_FAIL, f"worker host {host_lbl} unhealthy or drifted ({svc_reason if not ok_svc else f'v{w_ver or "unknown"} != v{target_ver}'})", detail={"source": "service_status", "host": host_lbl, "version": w_ver, "target_version": target_ver}, remediation="Run `code-mower worker service status` or `code-mower worker self-update --apply` on the worker host."))
    if skip_smoke or offline:
        out.append(DoctorCheck("fleet.worker_smoke", STATUS_SKIP, "skipped (--skip-smoke)" if skip_smoke else "skipped in --offline mode"))
    elif invalid_host_err is not None:
        out.append(DoctorCheck("fleet.worker_smoke", STATUS_FAIL, f"worker smoke failed: {invalid_host_err}"))
    elif worker_smoke_fn is None and remote_host is None and not has_local_plist and not (base_home is not None and (base_home / worker.DEFAULT_WORKER_ENV_REL).is_file()):
        out.append(DoctorCheck("fleet.worker_smoke", STATUS_SKIP, "skipped (no local worker.env or --worker-host configured)"))
    else:
        try:
            smoke_timeout = min(fleet_exec.MAX_SMOKE_TIMEOUT, max(timeout, fleet_exec.DEFAULT_SMOKE_TIMEOUT))
            sm = worker_smoke_fn(remote_host, smoke_timeout) if worker_smoke_fn is not None else worker_service.run_worker_smoke(host=remote_host, timeout=smoke_timeout, run=(_safe_run if remote_host is not None else None), env=safe_env, home=home)
        except (worker_service.WorkerServiceError, fleet_exec.RunnerError) as exc:
            out.append(DoctorCheck("fleet.worker_smoke", STATUS_FAIL, f"worker smoke failed: {exc}"))
        else:
            lanes_map = {str(c.get("provider")): str(c.get("status") or ("ok" if c.get("ok") else "failed")) for c in (sm.get("checks") or ()) if isinstance(c, Mapping) and c.get("provider")}
            summary_txt = ", ".join(f"{k}:{v}" for k, v in lanes_map.items()) or str(sm.get("status") or "unknown")
            out.append(DoctorCheck("fleet.worker_smoke", STATUS_PASS, f"worker smoke passed ({summary_txt})", detail={"lanes": lanes_map}) if sm.get("ok") is True else DoctorCheck("fleet.worker_smoke", STATUS_FAIL, f"worker smoke failed ({summary_txt})", detail={"lanes": lanes_map}, remediation="Run `code-mower worker smoke` to diagnose failing provider lanes."))
    return out
