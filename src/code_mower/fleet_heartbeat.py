"""Transition-only daily fleet health heartbeat (`code-mower fleet heartbeat`)."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime, timezone
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any

from . import doctor_fleet, file_locks, fleet_exec
from .doctor_checks.github_api import _sanitized_http_status
from .doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_SKIP, STATUS_WARN

SCHEMA_VERSION, STATUS_OK, VALID_STATUSES = "code_mower.fleet_heartbeat.v1", "ok", frozenset({"ok", STATUS_WARN, STATUS_FAIL})
LAUNCHD_LABEL, DEFAULT_LAUNCHD_HOUR, DEFAULT_LAUNCHD_MINUTE = "ai.codemower.fleet-heartbeat", 9, 0
MAX_STATE_BYTES, MAX_COMMENT_BYTES, MAX_COMMENT_CHECKS, MAX_TARGET_SLOTS = 64 * 1024, 32 * 1024, 30, 16
_DEFAULT_LAUNCHD_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
_LAUNCHD_ENV_KEYS = ("CODE_MOWER_STATE_DIR", "CODE_MOWER_CONFIG_DIR", "XDG_CONFIG_HOME", "CODE_MOWER_FLEET_REPOS", "CODE_MOWER_FLEET_WORKER_HOST", "CODE_MOWER_FLEET_RUNNERS_HOST", "CODE_MOWER_CLOUD_GATE_URL", "GH_HOST")
_ISSUE_NUM_RE, _SAFE_CHECK_ID_RE, _SAFE_LABEL_RE = re.compile(r"^[1-9][0-9]{0,9}\Z"), re.compile(r"[^A-Za-z0-9._:/-]+"), re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_WORKER_DUAL_CHECKS, _WORKER_MODES = frozenset({"fleet.worker_online", "fleet.worker_version"}), frozenset({"direct", "pool"})
FleetDoctorFn, RunnersSmokeFn, NotifyIssueFn = Callable[..., doctor_fleet.FleetReport | Mapping[str, Any]], Callable[..., Mapping[str, Any]], Callable[..., str | None]

def default_state_path(*, state_file: Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    if state_file is not None: return state_file.expanduser()  # noqa: E701
    if raw_dir := str((os.environ if env is None else env).get("CODE_MOWER_STATE_DIR") or "").strip(): return Path(raw_dir).expanduser() / "fleet-heartbeat-state.json"  # noqa: E701
    return (home if home is not None else Path.home()) / ".cache" / "code-mower" / "fleet-heartbeat-state.json"

def parse_github_issue(raw: str) -> tuple[str, int]:
    text = raw.strip()
    if not text or "#" not in text or any(ch.isspace() or ord(ch) < 32 for ch in text): raise ValueError(f"invalid --github-issue {raw!r}: expected owner/repo#N")  # noqa: E701
    repo_part, num_part = text.split("#", 1)
    if "#" in num_part or not _ISSUE_NUM_RE.fullmatch(num_part): raise ValueError(f"invalid --github-issue {raw!r}: expected owner/repo#N")  # noqa: E701
    return fleet_exec.validate_repo(repo_part), int(num_part)

def _sanitize_id(raw: Any) -> str: return (_SAFE_CHECK_ID_RE.sub("_", str(raw or "").strip()).strip("_")[:160]) or "unknown"  # noqa: E701
def _parse_utc(raw: Any) -> datetime | None:
    if isinstance(raw, str) and (text := raw.strip()):
        with suppress(ValueError):
            dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return None
def _validate_finite(name: str, value: float, *, max_value: float | None = None, allow_zero: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0 or (not allow_zero and value == 0) or (max_value is not None and value > max_value):
        raise ValueError(f"{name} must be a valid finite number")
    return float(value)
def _no_ctrl(name: str, value: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value): raise ValueError(f"{name} contains control characters")  # noqa: E701
    return value
def _write_private_exclusive(path: Path, text: str, *, fsync: bool = False) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1; fh.write(text)  # noqa: E702
            if fsync: fh.flush(); os.fsync(fh.fileno())  # noqa: E701, E702
    finally:
        if fd >= 0: os.close(fd)  # noqa: E701
def _check_parent_and_target(path: Path, action: str) -> None:
    for check_p, kind in ((path.parent, "parent"), (path, "target")):
        with suppress(FileNotFoundError):
            st = os.lstat(check_p)
            if stat.S_ISLNK(st.st_mode) or (kind == "parent" and not stat.S_ISDIR(st.st_mode)) or (kind == "target" and not stat.S_ISREG(st.st_mode)):
                raise ValueError(f"refusing to {action} heartbeat state: {kind} path is a symlink or invalid type")

@contextmanager
def _state_lock(path: Path, *, timeout: float) -> Iterator[None]:
    _check_parent_and_target(path, "lock")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pst = os.lstat(path.parent)
    if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode): raise ValueError("refusing to lock heartbeat state: parent path is a symlink")  # noqa: E701
    lock_path = path.parent / f".{path.name}.lock"
    try: fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)  # noqa: E701
    except OSError as exc: raise ValueError("refusing to lock heartbeat state: lock path is a symlink" if exc.errno == errno.ELOOP else f"cannot open heartbeat lock: {exc.strerror or exc.__class__.__name__}") from exc  # noqa: E701
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode): raise ValueError("refusing to lock heartbeat state: lock path is not a regular file")  # noqa: E701
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "r+", encoding="utf-8") as fh:
            fd = -1
            with file_locks.exclusive_handle_lock(fh, timeout_seconds=max(timeout * 2.0, 30.0)): yield  # noqa: E701
    finally:
        if fd >= 0: os.close(fd)  # noqa: E701

def _normalize_health(doctor_report: doctor_fleet.FleetReport | Mapping[str, Any], smoke_report: Mapping[str, Any] | None) -> tuple[str, str, list[str], list[str], dict[str, int], set[str], set[str], set[str], set[str], set[str], set[str], dict[str, list[str]], set[str], set[str], bool]:
    failing, warning, skipped, passed, pool_worker_passed, direct_worker_passed, worker_probe_modes, worker_failed_modes = set(), set(), set(), set(), set(), set(), set(), set()
    worker_failed_checks: dict[str, set[str]] = {}
    cred_na_skipped: set[str] = set()
    vars_failed_repos: set[str] = set()
    vars_fetch_unattributed = False
    doc_checks = doctor_report.checks if isinstance(doctor_report, doctor_fleet.FleetReport) else doctor_report.get("checks")
    counts = {"doctor_total": 0, "doctor_passed": 0, "doctor_warnings": 0, "doctor_failures": 0, "smoke_total": 0, "smoke_passed": 0, "smoke_failed": 0}
    if isinstance(doc_checks, Sequence) and not isinstance(doc_checks, (str, bytes)):
        for item in doc_checks:
            name = (item.get("name") or item.get("id")) if isinstance(item, Mapping) else getattr(item, "name", None)
            st = str((item.get("status") if isinstance(item, Mapping) else getattr(item, "status", "")) or "").strip().lower()
            cid = _canon_check_id(_sanitize_id(name))
            detail = item.get("detail") if isinstance(item, Mapping) else getattr(item, "detail", None)
            src = str(detail.get("source") or "").strip().lower() if isinstance(detail, Mapping) else ""
            if st == STATUS_SKIP and cid.startswith("fleet.credentials."):
                if isinstance(detail, Mapping) and detail.get("mode") in {"cloud_zero_workflow", "not_applicable"}:
                    cred_na_skipped.add(cid)
            if st != STATUS_SKIP:
                if cid == "fleet.vars.fetch" and st != STATUS_PASS:
                    if isinstance(detail, Mapping) and isinstance(errs := detail.get("errors"), Mapping) and errs:
                        vars_failed_repos.update(str(r).strip().lower() for r in errs if isinstance(r, str) and r.strip())
                    else:
                        vars_fetch_unattributed = True
                if cid in _WORKER_DUAL_CHECKS:
                    if src == "readyz":
                        worker_probe_modes.add("pool")
                        if st == STATUS_PASS: pool_worker_passed.add(cid)  # noqa: E701
                        else: worker_failed_modes.add("pool"); worker_failed_checks.setdefault(cid, set()).add("pool")  # noqa: E701, E702
                    elif src == "service_status":
                        worker_probe_modes.add("direct")
                        if st == STATUS_PASS: direct_worker_passed.add(cid)  # noqa: E701
                        else: worker_failed_modes.add("direct"); worker_failed_checks.setdefault(cid, set()).add("direct")  # noqa: E701, E702
                elif cid == "fleet.worker_host":
                    worker_probe_modes.add("direct")
                    if st == STATUS_PASS: direct_worker_passed.add(cid)  # noqa: E701
            counts["doctor_total"] += 1
            if st == STATUS_PASS: counts["doctor_passed"] += 1; passed.add(cid)  # noqa: E701, E702
            elif st == STATUS_WARN: counts["doctor_warnings"] += 1; warning.add(cid)  # noqa: E701, E702
            elif st == STATUS_SKIP: skipped.add(cid)  # noqa: E701
            else: counts["doctor_failures"] += 1; failing.add(cid)  # noqa: E701, E702
    elif isinstance(doctor_report, Mapping) and str(doctor_report.get("status") or "").lower() not in {STATUS_PASS, STATUS_OK}:
        counts["doctor_failures"] += 1; failing.add("fleet.doctor")  # noqa: E702
    if smoke_report is not None:
        raw_checks, had_fail = smoke_report.get("checks"), False
        if isinstance(raw_checks, Sequence) and not isinstance(raw_checks, (str, bytes)):
            for item in raw_checks:
                counts["smoke_total"] += 1
                if isinstance(item, Mapping) and item.get("ok") is True and str(item.get("status") or "").strip().lower() == STATUS_OK: counts["smoke_passed"] += 1  # noqa: E701
                else: counts["smoke_failed"], had_fail = counts["smoke_failed"] + 1, True; failing.add(f"smoke.{_sanitize_id(str(item.get('provider') or 'unknown').lower()) if isinstance(item, Mapping) else 'runner'}")  # noqa: E701, E702
        if smoke_report.get("ok") is not True and not had_fail: counts["smoke_failed"] += 1; failing.add("smoke.runner")  # noqa: E701, E702
        if isinstance(vi := smoke_report.get("venv_issues"), Sequence) and not isinstance(vi, (str, bytes)) and len(vi) > 0: warning.add("smoke.venv")  # noqa: E701
    failing_checks, warning_checks = sorted(failing), sorted(warning - failing)
    status = STATUS_FAIL if failing_checks else (STATUS_WARN if warning_checks else STATUS_OK)
    wfc_sorted = {cid: sorted(ms) for cid, ms in sorted(worker_failed_checks.items())}
    return status, _fingerprint_for(failing_checks, warning_checks), failing_checks, warning_checks, counts, skipped, passed, pool_worker_passed, direct_worker_passed, worker_probe_modes, worker_failed_modes, wfc_sorted, cred_na_skipped, vars_failed_repos, vars_fetch_unattributed

def _norm_host(h: Any) -> str: return "local" if (s := str(h or "").strip()) in {"", "local"} else s  # noqa: E701
def _scope_worker_host(scope: Mapping[str, Any]) -> str:
    raw = scope.get("worker_host")
    return _norm_host(raw) if (isinstance(raw, str) and raw.strip()) else _norm_host(scope.get("runners_host"))
def _resolve_worker_host(worker_host: str | None, *, eff_env: Mapping[str, str], cfg: Mapping[str, Any], cfg_err: Any, ignore_invalid_env: bool = False) -> str | None:
    if worker_host is not None:
        return doctor_fleet._validate_fleet_host(worker_host, "--worker-host")
    if (raw_env := eff_env.get("CODE_MOWER_FLEET_WORKER_HOST")) is not None and str(raw_env).strip():
        if ignore_invalid_env:
            with suppress(ValueError, fleet_exec.RunnerError):
                return doctor_fleet._validate_fleet_host(raw_env, "CODE_MOWER_FLEET_WORKER_HOST")
        else:
            return doctor_fleet._validate_fleet_host(raw_env, "CODE_MOWER_FLEET_WORKER_HOST")
    if cfg_err is None and isinstance(cfg_wh := cfg.get("worker_host"), str) and cfg_wh.strip():
        return doctor_fleet._validate_fleet_host(cfg_wh, "worker_host")
    return None
def _is_str_list(val: Any) -> bool: return val is None or (isinstance(val, list) and all(isinstance(x, str) for x in val))  # noqa: E701
def _is_mode_list(val: Any) -> bool:
    return val is None or (isinstance(val, list) and all(isinstance(x, str) and x in _WORKER_MODES for x in val))
def _is_mode_map(val: Any) -> bool:
    return val is None or (isinstance(val, dict) and all(isinstance(k, str) and isinstance(v, list) and all(isinstance(x, str) and x in _WORKER_MODES for x in v) for k, v in val.items()))
def _valid_scope(val: Any) -> bool:
    return val is None or (isinstance(val, dict) and _is_str_list(val.get("repos")) and _is_str_list(val.get("smoke_providers")) and _is_mode_list(val.get("worker_probe_modes")) and _is_mode_list(val.get("worker_failed_modes")) and _is_mode_map(val.get("worker_failed_checks")) and isinstance(val.get("runners_host", ""), str) and isinstance(val.get("worker_host", ""), str) and isinstance(val.get("cloud_gate_url", ""), str) and isinstance(val.get("gh_host", ""), str) and isinstance(val.get("offline", False), bool) and isinstance(val.get("skip_smoke", False), bool) and isinstance(val.get("skip_worker", False), bool))
def _valid_entry(data: Any) -> bool:
    st_val = data.get("status") if isinstance(data, dict) else None
    return isinstance(data, dict) and isinstance(st_val, str) and st_val in VALID_STATUSES and isinstance(data.get("fingerprint"), str) and bool(data["fingerprint"]) and (data.get("last_notified_at") is None or _parse_utc(data.get("last_notified_at")) is not None) and (data.get("checked_at") is None or _parse_utc(data.get("checked_at")) is not None) and _is_str_list(data.get("failing_checks")) and _is_str_list(data.get("warning_checks")) and _valid_scope(data.get("scope")) and _valid_scope(data.get("verified_scope"))
def _scope_repos(scope: Any) -> set[str]:
    if not isinstance(scope, Mapping):
        return set()
    return {str(r).strip().lower() for r in (scope.get("repos") or ()) if isinstance(r, str) and r.strip()}
def _resource_covers(cur: Mapping[str, Any], prev: Any) -> bool:
    if not isinstance(prev, Mapping): return False  # noqa: E701
    return _scope_repos(prev) <= _scope_repos(cur) and _norm_host(cur.get("runners_host")) == _norm_host(prev.get("runners_host")) and _scope_worker_host(cur) == _scope_worker_host(prev) and (not prev.get("cloud_gate_url") or cur.get("cloud_gate_url") == prev.get("cloud_gate_url")) and str(cur.get("gh_host") or "github.com").lower() == str(prev.get("gh_host") or "github.com").lower()
def _scope_covers(cur: Mapping[str, Any], prev: Any) -> bool:
    if not _resource_covers(cur, prev): return False  # noqa: E701
    return set(prev.get("smoke_providers") or ()) <= set(cur.get("smoke_providers") or ()) and (bool(prev.get("offline")) or not bool(cur.get("offline"))) and (bool(prev.get("skip_smoke")) or not bool(cur.get("skip_smoke"))) and (bool(prev.get("skip_worker")) or not bool(cur.get("skip_worker")))
def _prev_worker_failed_modes(cid: str, prev: Mapping[str, Any] | None, *, prev_checks: set[str] | frozenset[str] = frozenset()) -> set[str]:
    if not isinstance(prev, Mapping):
        return set()
    if isinstance(wfc := prev.get("worker_failed_checks"), Mapping):
        return set(wfc.get(cid) or ())
    if "worker_failed_modes" in prev:
        return set(prev.get("worker_failed_modes") or ())
    if not prev.get("cloud_gate_url"):
        return {"direct"}
    if prev.get("offline") or "fleet.cloud_gate.readyz" in prev_checks:
        return {"direct", "pool"}
    return {"pool"}
def _is_offline_unverified(cid: str, cur: Mapping[str, Any], prev: Mapping[str, Any] | None) -> bool:
    if not (cur.get("offline") and not (isinstance(prev, Mapping) and prev.get("offline"))):
        return False
    if cid == "fleet.runners":
        return cur.get("runners_host") != "local"
    if cid == "fleet.worker_online":
        return _scope_worker_host(cur) != "local" or bool(cur.get("cloud_gate_url"))
    return cid not in {"fleet.config", "fleet.release_target", "fleet.agent_rules"}
def _verified_worker_modes(cid: str, cur: Mapping[str, Any], prev: Mapping[str, Any] | None, skipped: set[str], passed: set[str] | frozenset[str], pool_worker_passed: set[str] | frozenset[str], direct_worker_passed: set[str] | frozenset[str]) -> set[str]:
    if cur.get("skip_worker") or cid in skipped or _is_offline_unverified(cid, cur, prev):
        return set()
    verified: set[str] = set()
    unattributed_pass = cid in passed and cid not in pool_worker_passed and cid not in direct_worker_passed
    if "fleet.cloud_gate.readyz" in passed and (cid in pool_worker_passed or unattributed_pass):
        verified.add("pool")
    if cid in direct_worker_passed or "fleet.worker_host" in passed or (unattributed_pass and not cur.get("cloud_gate_url")):
        verified.add("direct")
    return verified
def _repo_check_info(cid: str) -> tuple[str, str] | None:
    if cid.startswith("fleet.credentials."):
        slug = cid[len("fleet.credentials.") :].lower()
        return (slug, "credentials") if "/" in slug else None
    if cid.startswith("fleet.repo."):
        rest = cid[len("fleet.repo.") :].lower()
        if "." in rest:
            slug, suffix = rest.rsplit(".", 1)
            return (slug, suffix) if "/" in slug and suffix else None
    return None
def _canon_check_id(cid: str) -> str:
    if (rc := _repo_check_info(cid)) is not None:
        return f"fleet.credentials.{rc[0]}" if rc[1] == "credentials" else f"fleet.repo.{rc[0]}.{rc[1]}"
    return cid
def _repo_was_inspected(slug: str, cur: Mapping[str, Any], skipped: set[str], aborted_repos: set[str] | frozenset[str], *, suffix: str = "") -> bool:
    return not cur.get("offline") and "fleet.repos" not in skipped and slug.lower() in _scope_repos(cur) and (suffix == "access" or slug.lower() not in aborted_repos)
def _vars_incomplete_for_repos(repos: set[str] | frozenset[str], aborted_repos: set[str] | frozenset[str], vars_failed_repos: set[str] | frozenset[str], vars_fetch_unattributed: bool) -> bool:
    if vars_fetch_unattributed:
        return True
    failed = aborted_repos | vars_failed_repos
    return bool(repos & failed) if repos else bool(failed)
def _is_unverified(cid: str, cur: Mapping[str, Any], prev: Mapping[str, Any] | None, skipped: set[str], passed: set[str] | frozenset[str] = frozenset(), pool_worker_passed: set[str] | frozenset[str] = frozenset(), direct_worker_passed: set[str] | frozenset[str] = frozenset(), *, prev_checks: set[str] | frozenset[str] = frozenset(), observed_non_skip: set[str] | frozenset[str] = frozenset(), cur_fail: set[str] | frozenset[str] = frozenset(), aborted_repos: set[str] | frozenset[str] = frozenset(), cred_na_skipped: set[str] | frozenset[str] = frozenset(), vars_failed_repos: set[str] | frozenset[str] = frozenset(), vars_fetch_unattributed: bool = False, cur_worker_failed_checks: Mapping[str, Sequence[str]] | None = None) -> bool:
    cid = _canon_check_id(cid)
    skipped = {_canon_check_id(s) for s in skipped}
    passed = {_canon_check_id(p) for p in passed}
    observed_non_skip = {_canon_check_id(o) for o in observed_non_skip}
    cur_fail = {_canon_check_id(f) for f in cur_fail}
    cred_na_skipped = {_canon_check_id(s) for s in cred_na_skipped}
    rc = _repo_check_info(cid)
    if cid in skipped:
        if rc is not None and rc[1] == "credentials" and cid in cred_na_skipped and _repo_was_inspected(rc[0], cur, skipped, aborted_repos, suffix="credentials"):
            pin_id = f"fleet.repo.{rc[0]}.version_pin"
            return not ((pin_id in passed or pin_id in observed_non_skip) and pin_id not in cur_fail)
        return True
    if any(_repo_check_info(s) is None and cid.startswith(f"{s}.") for s in skipped) or ("fleet.repos" in skipped and cid.startswith(("fleet.repo.", "fleet.credentials.", "fleet.vars."))): return True  # noqa: E701
    if rc is not None and rc[1] != "access" and rc[0] in aborted_repos and cid not in passed and cid not in observed_non_skip:
        return True
    if cid.startswith("fleet.vars.") and cid != "fleet.vars.fetch":
        scope_repos = _scope_repos(prev) if isinstance(prev, Mapping) else _scope_repos(cur)
        if _vars_incomplete_for_repos(scope_repos, aborted_repos, vars_failed_repos, vars_fetch_unattributed) and cid not in cur_fail:
            return True
    if cid == "fleet.worker" or cid.startswith(("fleet.worker_", "fleet.worker.")):
        if cur.get("skip_worker") or (cid == "fleet.worker_smoke" and cur["skip_smoke"]):
            return True
        if cid == "fleet.worker_host":
            if cid not in passed and cid not in observed_non_skip and not (_WORKER_DUAL_CHECKS <= set(direct_worker_passed)):
                return True
        elif cid in _WORKER_DUAL_CHECKS:
            if prev_modes := _prev_worker_failed_modes(cid, prev, prev_checks=prev_checks):
                verified = _verified_worker_modes(cid, cur, prev, skipped, passed, pool_worker_passed, direct_worker_passed)
                probed = verified | (set((cur_worker_failed_checks or {}).get(cid) or ()) if cid in observed_non_skip else set())
                if prev_modes - probed:
                    return True
            else:
                if cid not in passed and cid not in observed_non_skip:
                    return True
                if (cur.get("cloud_gate_url") or (isinstance(prev, Mapping) and prev.get("cloud_gate_url"))) and "fleet.cloud_gate.readyz" not in passed and cid not in observed_non_skip:
                    return True
        elif cid not in passed and cid not in observed_non_skip:
            return True
    if cid in {"smoke.runner", "smoke.venv"}: return bool(cur["skip_smoke"])  # noqa: E701
    if cid.startswith("smoke."): return bool(cur["skip_smoke"]) or cid[6:] not in set(cur["smoke_providers"])  # noqa: E701
    return _is_offline_unverified(cid, cur, prev)
def _merge_worker_failed_checks(cur: Mapping[str, Any], prev: Mapping[str, Any]) -> dict[str, list[str]] | None:
    cur_wfc, prev_wfc = cur.get("worker_failed_checks"), prev.get("worker_failed_checks")
    if isinstance(cur_wfc, Mapping) and isinstance(prev_wfc, Mapping):
        merged: dict[str, set[str]] = {}
        for src in (cur_wfc, prev_wfc):
            for cid, modes in src.items():
                if modes:
                    merged.setdefault(cid, set()).update(modes)
        return {cid: sorted(ms) for cid, ms in sorted(merged.items()) if ms}
    return None
def _merge_worker_failed_modes(cur: Mapping[str, Any], prev: Mapping[str, Any]) -> list[str] | None:
    cur_m = set(cur.get("worker_failed_modes") or ())
    if "worker_failed_modes" in prev:
        return sorted(cur_m | set(prev.get("worker_failed_modes") or ()))
    if not cur_m:
        return None
    return sorted(cur_m | _prev_worker_failed_modes("fleet.worker_online", prev))
def _merge_scope(cur: Mapping[str, Any], prev: Mapping[str, Any] | None, *, worker_failed_checks: Mapping[str, Sequence[str]] | None = None, worker_failed_modes: Sequence[str] | None = None) -> dict[str, Any]:
    if not isinstance(prev, Mapping):
        merged = dict(cur)
        if worker_failed_checks is not None:
            merged["worker_failed_checks"] = {cid: sorted(set(ms)) for cid, ms in sorted(worker_failed_checks.items()) if ms}
        if worker_failed_modes is not None:
            merged["worker_failed_modes"] = sorted(set(worker_failed_modes))
        return merged
    merged = {**cur, "offline": bool(cur["offline"] and prev.get("offline")), "skip_smoke": bool(cur["skip_smoke"] and prev.get("skip_smoke")), "skip_worker": bool(cur.get("skip_worker") and prev.get("skip_worker")), "smoke_providers": sorted(set(cur["smoke_providers"]) | set(prev.get("smoke_providers") or ())), "worker_probe_modes": sorted(set(cur.get("worker_probe_modes") or ()) | set(prev.get("worker_probe_modes") or ()))}
    if worker_failed_checks is not None:
        merged["worker_failed_checks"] = {cid: sorted(set(ms)) for cid, ms in sorted(worker_failed_checks.items()) if ms}
    elif (wfc := _merge_worker_failed_checks(cur, prev)) is not None:
        merged["worker_failed_checks"] = wfc
    else:
        merged.pop("worker_failed_checks", None)
    if worker_failed_modes is not None:
        merged["worker_failed_modes"] = sorted(set(worker_failed_modes))
    elif (mf := _merge_worker_failed_modes(cur, prev)) is None:
        merged.pop("worker_failed_modes", None)
    else:
        merged["worker_failed_modes"] = mf
    return merged
def _fingerprint_for(failing_checks: Sequence[str], warning_checks: Sequence[str]) -> str:
    if not failing_checks and not warning_checks:
        return STATUS_OK
    canonical = json.dumps({"fail": list(failing_checks), "warn": list(warning_checks)}, separators=(",", ":"), sort_keys=True)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"
def _entry_required_worker_modes(entry: Mapping[str, Any]) -> set[str]:
    sc = entry.get("scope")
    checks = set(entry.get("failing_checks") or ()) | set(entry.get("warning_checks") or ())
    req: set[str] = set()
    for cid in checks:
        if cid in _WORKER_DUAL_CHECKS:
            req |= _prev_worker_failed_modes(cid, sc, prev_checks=checks)
        elif cid == "fleet.worker_host":
            req.add("direct")
    return req
def _is_covered_entry_fresh(entry: Mapping[str, Any], own_entries: Sequence[Mapping[str, Any]]) -> bool:
    cov_dt = _parse_utc(entry.get("checked_at"))
    req_modes = _entry_required_worker_modes(entry)
    for own in own_entries:
        own_dt = _parse_utc(own.get("checked_at"))
        if own_dt is None:
            continue
        own_vscope = own.get("scope") if own.get("status") == STATUS_OK else own.get("verified_scope")
        if not isinstance(own_vscope, Mapping) or not _scope_covers(own_vscope, entry.get("scope")):
            continue
        if "worker_probe_modes" in own_vscope and not (req_modes <= set(own_vscope.get("worker_probe_modes") or ())):
            continue
        if cov_dt is None or cov_dt <= own_dt:
            return False
    return True
def _encode_bounded_state(state: Mapping[str, Any], *, keep_key: str | None = None) -> str:
    payload = json.loads(json.dumps(dict(state)))
    if isinstance(tmap := payload.get("targets"), dict):
        ok_keys = sorted((k for k, v in tmap.items() if k != keep_key and v.get("status") == STATUS_OK), key=lambda k: str(tmap[k].get("checked_at") or ""))
        while len(tmap) > MAX_TARGET_SLOTS and ok_keys: tmap.pop(ok_keys.pop(0), None)  # noqa: E701
        encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        while len(encoded.encode("utf-8")) > MAX_STATE_BYTES and ok_keys: tmap.pop(ok_keys.pop(0), None); encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"  # noqa: E701, E702
    else:
        encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if len(encoded.encode("utf-8")) > MAX_STATE_BYTES: raise ValueError("heartbeat state exceeds 64KB limit")  # noqa: E701
    return encoded

def load_heartbeat_state(path: Path) -> dict[str, Any] | None:
    try: pst = os.lstat(path.parent)  # noqa: E701
    except FileNotFoundError: return None  # noqa: E701
    if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode): raise ValueError("refusing to read heartbeat state: parent path must be a non-symlink directory")  # noqa: E701
    try: fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))  # noqa: E701
    except FileNotFoundError: return None  # noqa: E701
    except OSError as exc: raise ValueError("refusing to read heartbeat state: target path is a symlink" if exc.errno == errno.ELOOP else f"cannot read heartbeat state: {exc.strerror or exc.__class__.__name__}") from exc  # noqa: E701
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_STATE_BYTES: raise ValueError("refusing to read heartbeat state: target must be a regular file <= 64KB")  # noqa: E701
        with os.fdopen(fd, "rb") as fh: fd, raw = -1, fh.read(MAX_STATE_BYTES + 1)  # noqa: E701
    finally:
        if fd >= 0: os.close(fd)  # noqa: E701
    if len(raw) > MAX_STATE_BYTES: raise ValueError("refusing to read heartbeat state: file exceeds 64KB limit")  # noqa: E701
    try: data = json.loads(raw.decode("utf-8"))  # noqa: E701
    except (UnicodeDecodeError, ValueError, RecursionError) as exc: raise ValueError("invalid heartbeat state JSON") from exc  # noqa: E701
    targets = data.get("targets") if isinstance(data, dict) else None
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION or not _valid_entry(data) or (targets is not None and (not isinstance(targets, dict) or any(not isinstance(k, str) or not _valid_entry(v) for k, v in targets.items()))):
        raise ValueError("invalid heartbeat state schema")
    return data

def save_heartbeat_state(path: Path, state: Mapping[str, Any], *, keep_key: str | None = None) -> None:
    _check_parent_and_target(path, "write")
    encoded = _encode_bounded_state(state, keep_key=keep_key)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pst = os.lstat(path.parent)
    if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode): raise ValueError("refusing to write heartbeat state: parent path is a symlink")  # noqa: E701
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    try:
        _write_private_exclusive(tmp_path, encoded, fsync=True)
        with suppress(FileNotFoundError):
            tst = os.lstat(path)
            if stat.S_ISLNK(tst.st_mode) or not stat.S_ISREG(tst.st_mode): raise ValueError("refusing to write heartbeat state: target path is a symlink or non-regular file")  # noqa: E701
        os.replace(tmp_path, path)
    except Exception:
        with suppress(OSError): os.unlink(tmp_path)  # noqa: E701
        raise

def evaluate_transition(prev_state: Mapping[str, Any] | None, *, status: str, fingerprint: str, now: datetime, remind_after_hours: float = 0.0) -> tuple[str, bool, bool]:
    prev_status, prev_fp = (str(prev_state.get("status")), str(prev_state.get("fingerprint"))) if prev_state is not None else (None, None)
    if status == STATUS_OK: return ("initial_ok", False, False) if prev_status is None else (("steady_ok", False, False) if prev_status == STATUS_OK else ("recovered", True, False))  # noqa: E701
    if prev_status is None or prev_status == STATUS_OK: return "degraded", True, False  # noqa: E701
    if prev_fp != fingerprint: return "changed", True, False  # noqa: E701
    if remind_after_hours > 0.0:
        last_dt = _parse_utc(prev_state.get("last_notified_at") if prev_state else None) or _parse_utc(prev_state.get("checked_at") if prev_state else None)
        if last_dt is None or (now - last_dt).total_seconds() >= remind_after_hours * 3600.0: return "steady_unhealthy", True, True  # noqa: E701
    return "steady_unhealthy", False, False

def render_heartbeat_markdown(payload: Mapping[str, Any]) -> str:
    c = payload.get("counts") or {}
    sec_lines: list[str] = []
    for heading, key in (("**Failing checks (IDs only):**", "failing_checks"), ("**Warning checks (IDs only):**", "warning_checks")):
        if items := list(payload.get(key) or []):
            sec_lines.extend(["", heading, *(f"- `{cid}`" for cid in items[:MAX_COMMENT_CHECKS]), *([f"- ... and {len(items) - MAX_COMMENT_CHECKS} more"] if len(items) > MAX_COMMENT_CHECKS else [])])
    body = "\n".join([f"### Code Mower Fleet Heartbeat: `{str(payload['status']).upper()}` (`{payload['transition']}`)", "", f"- Checked at: `{payload['checked_at']}`", f"- Transition: `{payload.get('previous_status') or 'none'} -> {payload['status']}` (`{payload['transition']}`)", f"- Fingerprint: `{payload['fingerprint']}`", f"- Checks: doctor {c.get('doctor_passed', 0)}/{c.get('doctor_total', 0)} passed ({c.get('doctor_warnings', 0)} warn, {c.get('doctor_failures', 0)} fail); smoke {c.get('smoke_passed', 0)}/{c.get('smoke_total', 0)} passed ({c.get('smoke_failed', 0)} fail)", *(["- Reminder: steady unhealthy state exceeded `--remind-after-hours` threshold."] if payload.get("reminder_due") else []), *sec_lines, "", "Run `code-mower doctor --fleet` and `code-mower runners smoke` locally for diagnostics."]) + "\n"
    suffix = "\n... (truncated to 32KB limit)\n"
    return body if len(body.encode("utf-8")) <= MAX_COMMENT_BYTES else body.encode("utf-8")[: MAX_COMMENT_BYTES - len(suffix.encode("utf-8"))].decode("utf-8", errors="ignore").rstrip() + suffix

def render_heartbeat_text(payload: Mapping[str, Any]) -> str:
    n = payload.get("notification") or {}
    return "\n".join(["Code Mower fleet heartbeat", f"Status: {payload['status']} (transition: {payload['transition']}, should_notify: {payload['should_notify']})", f"Fingerprint: {payload['fingerprint']}", f"State updated: {payload['state_updated']} ({payload['state_file']})", f"Notification: mode={n.get('mode', 'none')} sent={n.get('sent', False)}" + (f" target={n['target']}" if n.get("target") else "") + (f" error={n['error']}" if n.get("error") else ""), *(f"{lbl}: {', '.join(items)}" for lbl, key in (("Failing check IDs", "failing_checks"), ("Warning check IDs", "warning_checks")) if (items := payload.get(key) or []))]) + "\n"

def _default_post_github_issue_comment(repo: str, issue_number: int, body: str, *, timeout: float, env: Mapping[str, str] | None = None, run: Callable[..., subprocess.CompletedProcess[str]] | None = None) -> str | None:
    gh_path = shutil.which("gh")
    if run is None and not gh_path: return "gh CLI not found on PATH"  # noqa: E701
    eff_env = dict(os.environ if env is None else env)
    try:
        if raw_host := str(eff_env.get("GH_HOST") or "").strip(): eff_env["GH_HOST"] = fleet_exec.validate_host(raw_host)  # noqa: E701
    except fleet_exec.RunnerError as exc: return str(exc)  # noqa: E701
    with tempfile.TemporaryDirectory(prefix="cm-heartbeat-") as tmp_dir:
        body_path = Path(tmp_dir) / "heartbeat.md"
        _write_private_exclusive(body_path, body)
        try: proc = (subprocess.run if run is None else run)([gh_path or "gh", "issue", "comment", str(issue_number), "--repo", repo, "--body-file", str(body_path)], shell=False, capture_output=True, text=True, check=False, timeout=timeout, env=eff_env)  # noqa: E701
        except (OSError, subprocess.SubprocessError) as exc: return f"gh issue comment failed: {exc.__class__.__name__}"  # noqa: E701
    if proc.returncode == 0: return None  # noqa: E701
    status = _sanitized_http_status(proc.stderr or "", proc.stdout or "")
    return f"HTTP {status}" if status is not None else f"gh issue comment failed (exit {proc.returncode})"

def _validated_launchd_env(eff_env: Mapping[str, str], *, skip_keys: frozenset[str] = frozenset(), best_effort_keys: frozenset[str] = frozenset()) -> dict[str, str]:
    out = {"PATH": _no_ctrl("PATH", str(eff_env.get("PATH") or "").strip() or _DEFAULT_LAUNCHD_PATH)}
    for key in _LAUNCHD_ENV_KEYS:
        if key in skip_keys: continue  # noqa: E701
        raw_val = eff_env.get(key)
        if not (val := str(raw_val or "").strip()): continue  # noqa: E701
        if key == "CODE_MOWER_CLOUD_GATE_URL": out[key] = doctor_fleet._validate_cloud_gate_url(val)  # noqa: E701
        elif key == "CODE_MOWER_FLEET_WORKER_HOST":
            try:
                out[key] = doctor_fleet._validate_fleet_host(str(raw_val), key)
            except (ValueError, fleet_exec.RunnerError):
                if key not in best_effort_keys:
                    raise
        elif key == "CODE_MOWER_FLEET_RUNNERS_HOST": out[key] = "local" if val == "local" else fleet_exec.validate_host(val)  # noqa: E701
        elif key == "GH_HOST": out[key] = fleet_exec.validate_host(val)  # noqa: E701
        else: out[key] = _no_ctrl(key, val)  # noqa: E701
    return out

def render_launchd_plist(*, program: Sequence[str] | None = None, fleet_repos: Sequence[str] | str | None = None, fleet_config: Path | None = None, worker_host: str | None = None, skip_worker: bool = False, runners_host: str | None = None, cloud_gate_url: str | None = None, target_version: str | None = None, providers: str | Sequence[str] | None = None, skip_smoke: bool = False, offline: bool = False, timeout: float = doctor_fleet.DEFAULT_TIMEOUT, smoke_timeout: float = fleet_exec.DEFAULT_SMOKE_TIMEOUT, state_file: Path | None = None, remind_after_hours: float = 0.0, github_issue: str | None = None, apply: bool = False, dry_run: bool = False, strict: bool = False, hour: int = DEFAULT_LAUNCHD_HOUR, minute: int = DEFAULT_LAUNCHD_MINUTE, label: str = LAUNCHD_LABEL, log_dir: Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> str:
    if isinstance(hour, bool) or not isinstance(hour, int) or not (0 <= hour <= 23) or isinstance(minute, bool) or not isinstance(minute, int) or not (0 <= minute <= 59) or not _SAFE_LABEL_RE.fullmatch(label):
        raise ValueError("invalid launchd schedule or label")
    _validate_finite("--timeout", timeout, max_value=doctor_fleet.MAX_TIMEOUT, allow_zero=False)
    _validate_finite("--remind-after-hours", remind_after_hours)
    if skip_worker and worker_host is not None: raise ValueError("--skip-worker cannot be combined with --worker-host")  # noqa: E701
    if not (skip_smoke or offline): fleet_exec.validate_smoke_timeout(smoke_timeout)  # noqa: E701
    if offline and apply and not dry_run and github_issue is not None and github_issue.strip(): raise ValueError("--offline cannot be combined with --github-issue --apply")  # noqa: E701
    eff_env = os.environ if env is None else env
    base_prog = [_no_ctrl("program", str(a)) for a in program if str(a)] if program is not None else ([os.path.abspath(c)] if (c := shutil.which("code-mower")) else [sys.executable, "-m", "code_mower.cli"])
    if not base_prog: raise ValueError("launchd program must not be empty")  # noqa: E701
    wh = doctor_fleet._validate_fleet_host(worker_host, "--worker-host") if worker_host is not None else ""
    rh = runners_host.strip() if runners_host is not None else ""
    tver = doctor_fleet._norm_ver(target_version) if target_version is not None else None
    if target_version is not None and tver is None: raise ValueError(f"invalid --target-version: {target_version!r}")  # noqa: E701
    issue_str = f"{rn[0]}#{rn[1]}" if (github_issue is not None and github_issue.strip() and (rn := parse_github_issue(github_issue))) else ""
    args = [*base_prog, "fleet", "heartbeat", *(tok for flag, val in (
        ("--fleet-repos", ",".join(doctor_fleet._parse_repo_list(fleet_repos)) if fleet_repos is not None else ""),
        ("--fleet-config", _no_ctrl("--fleet-config", os.path.abspath(str(fleet_config.expanduser()))) if fleet_config is not None else ""),
        ("--worker-host", wh),
        ("--runners-host", ("local" if rh == "local" else fleet_exec.validate_host(rh)) if rh else ""),
        ("--cloud-gate-url", doctor_fleet._validate_cloud_gate_url(cloud_gate_url) if (cloud_gate_url is not None and cloud_gate_url.strip()) else ""),
        ("--target-version", tver or ""),
        ("--providers", ",".join(fleet_exec.validate_smoke_providers(providers)) if (not (skip_smoke or offline) and providers is not None) else ""),
        ("--timeout", f"{timeout:g}" if timeout != doctor_fleet.DEFAULT_TIMEOUT else ""),
        ("--smoke-timeout", f"{smoke_timeout:g}" if (not (skip_smoke or offline) and smoke_timeout != fleet_exec.DEFAULT_SMOKE_TIMEOUT) else ""),
        ("--state-file", _no_ctrl("--state-file", os.path.abspath(str(state_file.expanduser()))) if state_file is not None else ""),
        ("--remind-after-hours", f"{remind_after_hours:g}" if remind_after_hours > 0.0 else ""),
        ("--github-issue", issue_str),
    ) if val for tok in (flag, val)), *(["--skip-worker"] if skip_worker else []), *(["--skip-smoke"] if skip_smoke else []), *(["--offline"] if offline else []), *(["--strict"] if strict else []), *(["--dry-run"] if dry_run else (["--apply"] if apply else []))]
    resolved_log_dir = Path(os.path.abspath(str((log_dir if log_dir is not None else ((home if home is not None else Path.home()) / "Library" / "Logs")).expanduser())))
    skip_env = frozenset({"CODE_MOWER_FLEET_WORKER_HOST"}) if worker_host is not None else frozenset()
    best_effort_env = frozenset({"CODE_MOWER_FLEET_WORKER_HOST"}) if skip_worker else frozenset()
    plist_env = {**_validated_launchd_env(eff_env, skip_keys=skip_env, best_effort_keys=best_effort_env), **({"PYTHONPATH": str(Path(__file__).resolve().parent.parent)} if "-m" in base_prog else {})}
    return plistlib.dumps({"Label": label, "ProgramArguments": args, "StartCalendarInterval": {"Hour": hour, "Minute": minute}, "RunAtLoad": False, "ProcessType": "Background", "EnvironmentVariables": plist_env, "StandardOutPath": _no_ctrl("StandardOutPath", str(resolved_log_dir / "code-mower-fleet-heartbeat.out.log")), "StandardErrorPath": _no_ctrl("StandardErrorPath", str(resolved_log_dir / "code-mower-fleet-heartbeat.err.log"))}, sort_keys=True).decode("utf-8")

def run_fleet_heartbeat(*, fleet_repos: Sequence[str] | str | None = None, fleet_config: Path | None = None, worker_host: str | None = None, skip_worker: bool = False, runners_host: str | None = None, cloud_gate_url: str | None = None, target_version: str | None = None, providers: str | Sequence[str] | None = None, skip_smoke: bool = False, offline: bool = False, timeout: float = doctor_fleet.DEFAULT_TIMEOUT, smoke_timeout: float = fleet_exec.DEFAULT_SMOKE_TIMEOUT, state_file: Path | None = None, remind_after_hours: float = 0.0, github_issue: str | None = None, apply: bool = False, dry_run: bool = False, fleet_doctor_fn: FleetDoctorFn | None = None, runners_smoke_fn: RunnersSmokeFn | None = None, notify_issue_fn: NotifyIssueFn | None = None, now_fn: Callable[[], datetime] | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: Path | None = None) -> dict[str, Any]:
    _validate_finite("--timeout", timeout, max_value=doctor_fleet.MAX_TIMEOUT, allow_zero=False)
    _validate_finite("--remind-after-hours", remind_after_hours)
    if skip_worker and worker_host is not None: raise ValueError("--skip-worker cannot be combined with --worker-host")  # noqa: E701
    eff_skip_smoke = bool(skip_smoke or offline)
    valid_providers = None if eff_skip_smoke else fleet_exec.validate_smoke_providers(providers)
    if not eff_skip_smoke: fleet_exec.validate_smoke_timeout(smoke_timeout)  # noqa: E701
    if runners_host is not None and runners_host.strip() and runners_host.strip() != "local": fleet_exec.validate_host(runners_host.strip())  # noqa: E701
    issue_target = parse_github_issue(github_issue) if (github_issue is not None and github_issue.strip()) else None
    if offline and apply and not dry_run and issue_target is not None: raise ValueError("--offline cannot be combined with --github-issue --apply")  # noqa: E701
    eff_env = os.environ if env is None else env
    cfg, cfg_err = doctor_fleet._load_fleet_config(fleet_config=fleet_config, env=eff_env, home=home)
    eff_worker_host = None if skip_worker else _resolve_worker_host(worker_host, eff_env=eff_env, cfg=cfg, cfg_err=cfg_err)
    resolved_state = default_state_path(state_file=state_file, env=eff_env, home=home)
    load_heartbeat_state(resolved_state)
    doctor_report = (doctor_fleet.run_fleet_doctor if fleet_doctor_fn is None else fleet_doctor_fn)(fleet_repos=fleet_repos, fleet_config=fleet_config, runners_host=runners_host, worker_host=eff_worker_host, skip_worker=skip_worker, cloud_gate_url=cloud_gate_url, target_version=target_version, offline=offline, skip_smoke=eff_skip_smoke, timeout=timeout, env=eff_env, home=home, cwd=cwd)
    cfg_host = cfg.get("runners_host") if isinstance(cfg.get("runners_host"), str) else ""
    cfg_gate = cfg.get("cloud_gate_url") if isinstance(cfg.get("cloud_gate_url"), str) else ""
    eff_runners = runners_host.strip() if (runners_host is not None and runners_host.strip()) else (str(eff_env.get("CODE_MOWER_FLEET_RUNNERS_HOST") or cfg_host).strip() or None)
    scope_wh = eff_worker_host if not skip_worker else _resolve_worker_host(None, eff_env=eff_env, cfg=cfg, cfg_err=cfg_err, ignore_invalid_env=True)
    norm_worker_host = _norm_host(scope_wh if scope_wh is not None else eff_runners)
    raw_gate = cloud_gate_url.strip() if (cloud_gate_url is not None and cloud_gate_url.strip()) else str(eff_env.get("CODE_MOWER_CLOUD_GATE_URL") or cfg_gate).strip()
    eff_gate = ""
    if raw_gate:
        with suppress(ValueError): eff_gate = doctor_fleet._validate_cloud_gate_url(raw_gate)  # noqa: E701
    smoke_report: Mapping[str, Any] | None = None
    if not eff_skip_smoke:
        try:
            smoke_host = None if eff_runners in {None, "local"} else fleet_exec.validate_host(eff_runners)
            if runners_smoke_fn is not None:
                smoke_report = runners_smoke_fn(host=smoke_host, providers=valid_providers, timeout=smoke_timeout)
            else:
                from . import runners as _runners

                smoke_report = _runners.run_runners_smoke(host=smoke_host, providers=valid_providers, timeout=smoke_timeout, env=eff_env, home=home)
        except fleet_exec.RunnerError: smoke_report = {"ok": False, "status": "error", "checks": []}  # noqa: E701
    status, fingerprint, failing_checks, warning_checks, counts, skipped_checks, passed_checks, pool_worker_passed, direct_worker_passed, worker_probe_modes, worker_failed_modes, worker_failed_checks, cred_na_skipped, vars_failed_repos, vars_fetch_unattributed = _normalize_health(doctor_report, smoke_report)
    raw_repos = doctor_report.repos if isinstance(doctor_report, doctor_fleet.FleetReport) else (doctor_report.get("repos") if isinstance(doctor_report, Mapping) else ())
    obs_provs = sorted({_sanitize_id(str(it.get("provider") or "").lower()) for it in (smoke_report.get("checks") or ()) if isinstance(it, Mapping) and str(it.get("provider") or "").strip()}) if (smoke_report is not None and isinstance(smoke_report.get("checks"), Sequence) and not isinstance(smoke_report.get("checks"), (str, bytes))) else []
    gh_host = fleet_exec.validate_host(str(eff_env.get("GH_HOST") or "github.com").strip() or "github.com").lower()
    cur_scope = {"repos": sorted({str(r).strip().lower() for r in (raw_repos or ()) if isinstance(r, str) and r.strip()}), "runners_host": _norm_host(eff_runners), "worker_host": norm_worker_host, "cloud_gate_url": eff_gate, "gh_host": gh_host, "offline": bool(offline), "skip_smoke": eff_skip_smoke, "skip_worker": bool(skip_worker), "smoke_providers": obs_provs, "worker_probe_modes": sorted(worker_probe_modes), "worker_failed_modes": sorted(worker_failed_modes), "worker_failed_checks": worker_failed_checks}
    res_parts: list[Any] = [cur_scope["repos"], cur_scope["runners_host"], *([cur_scope["worker_host"]] if cur_scope["worker_host"] != cur_scope["runners_host"] else []), cur_scope["cloud_gate_url"], gh_host]
    res_key = hashlib.sha256(json.dumps(res_parts, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
    target_str, read_only = (f"{issue_target[0]}#{issue_target[1]}" if issue_target is not None else None), bool(dry_run or (issue_target is not None and not apply))
    target_prefix = f"issue:{gh_host}/{target_str}" if target_str is not None else f"local:{gh_host}"
    legacy_prefix = ("local" if target_str is None else f"issue:{target_str}") if gh_host == "github.com" else ""
    prefixes = (target_prefix, legacy_prefix) if legacy_prefix else (target_prefix,)
    slot_key = f"{target_prefix}::{res_key}"
    with (nullcontext() if read_only else _state_lock(resolved_state, timeout=timeout)):
        root_state = load_heartbeat_state(resolved_state)
        targets_map = dict(root_state.get("targets") or {}) if root_state is not None else {}
        same_res = lambda sc: isinstance(sc, Mapping) and sorted(_scope_repos(sc)) == cur_scope["repos"] and _norm_host(sc.get("runners_host")) == cur_scope["runners_host"] and _scope_worker_host(sc) == cur_scope["worker_host"] and str(sc.get("cloud_gate_url") or "") == cur_scope["cloud_gate_url"] and str(sc.get("gh_host") or "github.com").lower() == gh_host  # noqa: E731
        legacy_same = [k for k, v in targets_map.items() if (k == target_prefix or (legacy_prefix and (k == legacy_prefix or k.startswith(f"{legacy_prefix}::")))) and same_res(v.get("scope"))]
        covered_keys = [k for k, v in targets_map.items() if any(k == p or k.startswith(f"{p}::") for p in prefixes) and k not in {slot_key, *legacy_same} and v.get("status") != STATUS_OK and _resource_covers(cur_scope, v.get("scope"))]
        own_keys = list(dict.fromkeys(k for k in (slot_key, *legacy_same) if k in targets_map))
        own_entries = [targets_map[k] for k in own_keys]
        active_covered_keys = [k for k in covered_keys if _is_covered_entry_fresh(targets_map[k], own_entries)]
        src_keys = list(dict.fromkeys([*own_keys, *active_covered_keys]))
        if not src_keys and target_prefix in targets_map and _scope_covers(cur_scope, targets_map[target_prefix].get("scope")): src_keys = [target_prefix]  # noqa: E701
        src_entries = [targets_map[k] for k in src_keys]
        if not src_entries and root_state is not None and "targets" not in root_state and issue_target is None and (same_res(root_state.get("scope")) or _scope_covers(cur_scope, root_state.get("scope"))): src_entries = [root_state]  # noqa: E701
        if len(src_entries) == 1:
            pe = src_entries[0]
            pf = sorted({_canon_check_id(c) for c in (pe.get("failing_checks") or ())})
            pw = sorted({_canon_check_id(c) for c in (pe.get("warning_checks") or ())} - set(pf))
            prev_state = {**pe, "failing_checks": pf, "warning_checks": pw, "fingerprint": _fingerprint_for(pf, pw)} if (pf != list(pe.get("failing_checks") or ()) or pw != list(pe.get("warning_checks") or ())) else pe
        elif len(src_entries) > 1:
            pf, msc = sorted({_canon_check_id(c) for e in src_entries for c in (e.get("failing_checks") or ())}), src_entries[0].get("scope")
            pw = sorted({_canon_check_id(c) for e in src_entries for c in (e.get("warning_checks") or ())} - set(pf))
            for e in src_entries[1:]: msc = _merge_scope(msc or cur_scope, e.get("scope"))  # noqa: E701
            pst = STATUS_FAIL if pf else (STATUS_WARN if pw else STATUS_OK)
            prev_state = {"status": pst, "fingerprint": _fingerprint_for(pf, pw), "failing_checks": pf, "warning_checks": pw, "checked_at": max((str(e.get("checked_at") or "") for e in src_entries), default="") or None, "last_notified_at": max((str(e.get("last_notified_at") or "") for e in src_entries), default="") or None, "scope": msc}
        else: prev_state = None  # noqa: E701
        now = datetime.now(timezone.utc) if now_fn is None else now_fn()
        now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        cur_fail_set, cur_warn_set = set(failing_checks), set(warning_checks)
        cur_issue_set = cur_fail_set | cur_warn_set
        cur_observed = passed_checks | cur_issue_set
        aborted_repos = {rc[0] for cid in cur_issue_set if (rc := _repo_check_info(cid)) is not None and rc[1] == "access"}
        def _is_unprobed_worker(c: str, csc: Mapping[str, Any] | None, cchecks: set[str]) -> bool:
            if not (c == "fleet.worker" or c.startswith(("fleet.worker_", "fleet.worker."))):
                return False
            if cur_scope.get("skip_worker") or (c == "fleet.worker_smoke" and cur_scope["skip_smoke"]) or _is_offline_unverified(c, cur_scope, csc):
                return True
            if c in _WORKER_DUAL_CHECKS:
                probed = _verified_worker_modes(c, cur_scope, csc, skipped_checks, passed_checks, pool_worker_passed, direct_worker_passed) | set(worker_failed_checks.get(c) or ())
                return bool(_prev_worker_failed_modes(c, csc, prev_checks=cchecks) - probed)
            if c == "fleet.worker_host":
                return c not in passed_checks and c not in cur_fail_set and c not in cur_warn_set and not (_WORKER_DUAL_CHECKS <= set(direct_worker_passed))
            return c not in passed_checks and c not in cur_fail_set and c not in cur_warn_set
        def _has_unprobed_worker_check(ce: Mapping[str, Any]) -> bool:
            csc, cchecks = ce.get("scope"), set(ce.get("failing_checks") or ()) | set(ce.get("warning_checks") or ())
            return any(_is_unprobed_worker(c, csc, cchecks) for c in cchecks)
        prunable_covered = {
            k for k in covered_keys
            if _scope_covers(cur_scope, targets_map[k].get("scope")) and (k not in active_covered_keys or (_entry_required_worker_modes(targets_map[k]) <= set(cur_scope.get("worker_probe_modes") or ()) and not _has_unprobed_worker_check(targets_map[k])))
        }
        retained_covered = [k for k in active_covered_keys if k not in prunable_covered]
        retained_set = set(retained_covered)
        merged_entries = [targets_map[k] for k in src_keys if k not in retained_set] if src_keys else src_entries
        merged_prev_scope = merged_entries[0].get("scope") if merged_entries else None
        for e in merged_entries[1:]: merged_prev_scope = _merge_scope(merged_prev_scope or cur_scope, e.get("scope"))  # noqa: E701
        own_unv_fail_set, own_unv_warn_set = set(), set()
        saved_wfc_sets: dict[str, set[str]] = {cid: set(ms) for cid, ms in worker_failed_checks.items()}
        unv_kw: dict[str, Any] = {
            "observed_non_skip": cur_issue_set,
            "cur_fail": cur_fail_set,
            "aborted_repos": aborted_repos,
            "cred_na_skipped": cred_na_skipped,
            "vars_failed_repos": vars_failed_repos,
            "vars_fetch_unattributed": vars_fetch_unattributed,
            "cur_worker_failed_checks": worker_failed_checks,
        }
        for e in merged_entries:
            if e.get("status") == STATUS_OK:
                continue
            esc = e.get("scope")
            e_fail = [_canon_check_id(c) for c in (e.get("failing_checks") or ())]
            e_warn = [_canon_check_id(c) for c in (e.get("warning_checks") or ())]
            e_checks = set(e_fail) | set(e_warn)
            for target_set, checks_list in ((own_unv_fail_set, e_fail), (own_unv_warn_set, e_warn)):
                for c in checks_list:
                    if _is_unverified(c, cur_scope, esc, skipped_checks, passed_checks, pool_worker_passed, direct_worker_passed, prev_checks=e_checks, **unv_kw):
                        target_set.add(c)
                        if c in _WORKER_DUAL_CHECKS and (rem := _prev_worker_failed_modes(c, esc, prev_checks=e_checks) - _verified_worker_modes(c, cur_scope, esc, skipped_checks, passed_checks, pool_worker_passed, direct_worker_passed)):
                            saved_wfc_sets.setdefault(c, set()).update(rem)
        ret_unv_fail_set, ret_unv_warn_set = set(), set()
        retained_updates: dict[str, dict[str, Any] | None] = {}
        def _is_resolved_or_self_verified(c: str, prev_repos: set[str]) -> bool:
            if c in cur_observed or c.startswith(("smoke.", "fleet.worker_", "fleet.worker.")) or c in {"fleet.worker", "fleet.config", "fleet.repos"}:
                return True
            if c == "fleet.vars.fetch":
                return not cur_scope["offline"] and "fleet.repos" not in skipped_checks and bool(cur_scope["repos"]) and not _vars_incomplete_for_repos(prev_repos, aborted_repos, vars_failed_repos, vars_fetch_unattributed) and c not in skipped_checks
            if (rc := _repo_check_info(c)) is not None:
                if not _repo_was_inspected(rc[0], cur_scope, skipped_checks, aborted_repos, suffix=rc[1]):
                    return False
                if c in skipped_checks:
                    pin_id = f"fleet.repo.{rc[0]}.version_pin"
                    return rc[1] == "credentials" and c in cred_na_skipped and pin_id in cur_observed and pin_id not in cur_fail_set
                return True
            return False
        for k in retained_covered:
            ce = targets_map[k]
            csc = ce.get("scope")
            ce_fail = [_canon_check_id(c) for c in (ce.get("failing_checks") or ())]
            ce_warn = [_canon_check_id(c) for c in (ce.get("warning_checks") or ())]
            cchecks = set(ce_fail) | set(ce_warn)
            prev_repos = _scope_repos(csc)
            full_cover = _scope_covers(cur_scope, csc)
            unv_f = {c for c in ce_fail if _is_unverified(c, cur_scope, csc, skipped_checks, passed_checks, pool_worker_passed, direct_worker_passed, prev_checks=cchecks, **unv_kw)}
            unv_w = {c for c in ce_warn if c not in unv_f and _is_unverified(c, cur_scope, csc, skipped_checks, passed_checks, pool_worker_passed, direct_worker_passed, prev_checks=cchecks, **unv_kw)}
            if not full_cover and status != STATUS_OK:
                unv_f = unv_f | {c for c in ce_fail if not _is_resolved_or_self_verified(c, prev_repos)}
                unv_w = (unv_w | {c for c in ce_warn if not _is_resolved_or_self_verified(c, prev_repos)}) - unv_f
            ret_unv_fail_set.update(unv_f); ret_unv_warn_set.update(unv_w)  # noqa: E702
            slot_drop_vf = {"fleet.vars.fetch"} if not _vars_incomplete_for_repos(prev_repos, aborted_repos, vars_failed_repos, vars_fetch_unattributed) else set()
            rem_f = sorted(unv_f | ((cchecks & cur_fail_set) - slot_drop_vf))
            rem_w = sorted((unv_w | ((cchecks & cur_warn_set) - slot_drop_vf)) - set(rem_f))
            if not rem_f and not rem_w:
                retained_updates[k] = None
            else:
                rem_wfc = {}
                for c in sorted((set(rem_f) | set(rem_w)) & _WORKER_DUAL_CHECKS):
                    modes = (_prev_worker_failed_modes(c, csc, prev_checks=cchecks) - _verified_worker_modes(c, cur_scope, csc, skipped_checks, passed_checks, pool_worker_passed, direct_worker_passed)) | set(worker_failed_checks.get(c) or ())
                    if modes:
                        rem_wfc[c] = sorted(modes)
                retained_updates[k] = {**ce, "status": STATUS_FAIL if rem_f else STATUS_WARN, "fingerprint": _fingerprint_for(rem_f, rem_w), "failing_checks": rem_f, "warning_checks": rem_w, "scope": {**(csc if isinstance(csc, Mapping) else {}), "worker_failed_checks": rem_wfc, "worker_failed_modes": sorted({m for ms in rem_wfc.values() for m in ms})}}
        unv_fail = sorted(own_unv_fail_set | ret_unv_fail_set)
        unv_warn = sorted((own_unv_warn_set | ret_unv_warn_set) - set(unv_fail))
        incomplete_ok = status == STATUS_OK and bool(unv_fail or unv_warn)
        own_failing, own_warning, own_status, own_fp, own_scope = failing_checks, warning_checks, status, fingerprint, cur_scope
        if not incomplete_ok and (own_unv_fail_set or own_unv_warn_set):
            own_failing = sorted(set(failing_checks) | own_unv_fail_set)
            own_warning = sorted((set(warning_checks) | own_unv_warn_set) - set(own_failing))
            own_status = STATUS_FAIL if own_failing else (STATUS_WARN if own_warning else STATUS_OK)
            own_fp = _fingerprint_for(own_failing, own_warning)
            saved_wfc = {cid: sorted(ms) for cid, ms in sorted(saved_wfc_sets.items()) if ms}
            own_scope = _merge_scope(cur_scope, merged_prev_scope, worker_failed_checks=saved_wfc, worker_failed_modes=sorted({m for ms in saved_wfc.values() for m in ms}))
        if not incomplete_ok and (unv_fail or unv_warn):
            failing_checks = sorted(set(failing_checks) | set(unv_fail))
            warning_checks = sorted((set(warning_checks) | set(unv_warn)) - set(failing_checks))
            status = STATUS_FAIL if failing_checks else (STATUS_WARN if warning_checks else STATUS_OK)
            fingerprint = _fingerprint_for(failing_checks, warning_checks)
        transition, should_notify, reminder_due = ("incomplete", False, False) if incomplete_ok else evaluate_transition(prev_state, status=status, fingerprint=fingerprint, now=now, remind_after_hours=remind_after_hours)
        notification: dict[str, Any] = {"mode": "dry_run" if read_only else ("apply" if issue_target else "none"), "target": target_str, "sent": False, "error": None}
        payload: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "mode": "dry_run" if dry_run else ("apply" if apply else "check"), "checked_at": now_iso, "status": status, "previous_status": prev_state.get("status") if prev_state else None, "transition": transition, "should_notify": should_notify, "reminder_due": reminder_due, "fingerprint": fingerprint, "previous_fingerprint": prev_state.get("fingerprint") if prev_state else None, "failing_checks": failing_checks, "warning_checks": warning_checks, "counts": counts, "state_file": str(resolved_state), "state_updated": False, "notification": notification}
        will_persist = not read_only and not incomplete_ok
        next_state_obj: dict[str, Any] | None = None
        if will_persist:
            last_notified = now_iso if should_notify else (prev_state.get("last_notified_at") if prev_state else None)
            retained_active = [upd for upd in retained_updates.values() if upd is not None]
            retained_req_modes = {m for upd in retained_active for m in _entry_required_worker_modes(upd)}
            retained_has_unmoded_worker = any(
                (c == "fleet.worker" or c.startswith(("fleet.worker_", "fleet.worker."))) and c not in _WORKER_DUAL_CHECKS and c != "fleet.worker_host"
                for upd in retained_active
                for c in (*(upd.get("failing_checks") or ()), *(upd.get("warning_checks") or ()))
            )
            verified_scope = {
                **cur_scope,
                "worker_probe_modes": sorted(set(cur_scope.get("worker_probe_modes") or ()) - retained_req_modes),
                **({"skip_worker": True} if retained_has_unmoded_worker else {}),
            }
            entry = {"status": own_status, "fingerprint": own_fp, "failing_checks": own_failing, "warning_checks": own_warning, "checked_at": now_iso, "last_notified_at": last_notified, "scope": own_scope, **({"verified_scope": verified_scope} if own_status != STATUS_OK else {})}
            new_targets = {k: v for k, v in targets_map.items() if k not in legacy_same and k not in prunable_covered}
            for k, upd in retained_updates.items():
                if upd is None: new_targets.pop(k, None)  # noqa: E701
                else: new_targets[k] = upd  # noqa: E701
            if root_state is not None and "targets" not in root_state and root_state not in src_entries and root_state.get("status") != STATUS_OK:
                new_targets.setdefault("local::legacy", {k: v for k, v in root_state.items() if k not in {"schema_version", "targets"}})
            new_targets[slot_key] = entry
            top_entry = entry if not (ret_unv_fail_set or ret_unv_warn_set) else {**entry, "status": status, "fingerprint": fingerprint, "failing_checks": failing_checks, "warning_checks": warning_checks}
            next_state_obj = {"schema_version": SCHEMA_VERSION, **top_entry, "targets": new_targets}
            _encode_bounded_state(next_state_obj, keep_key=slot_key)
        if issue_target is not None and should_notify and apply and not dry_run and not offline:
            err = (_default_post_github_issue_comment if notify_issue_fn is None else notify_issue_fn)(issue_target[0], issue_target[1], render_heartbeat_markdown(payload), timeout=timeout, env=eff_env)
            notification["sent"], notification["error"] = err is None, err
        if will_persist and notification["error"] is None and next_state_obj is not None:
            save_heartbeat_state(resolved_state, next_state_obj, keep_key=slot_key)
            payload["state_updated"] = True
        return payload

def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="code-mower fleet heartbeat", description="Run a transition-only daily fleet health heartbeat.")
    for flags, kw in ((("--fleet-repos",), {"action": "append", "default": None}), (("--fleet-config",), {"type": Path, "default": None}), (("--worker-host",), {"default": None}), (("--skip-worker",), {"action": "store_true"}), (("--runners-host",), {"default": None}), (("--cloud-gate-url",), {"default": None}), (("--target-version",), {"default": None}), (("--providers",), {"default": None}), (("--skip-smoke",), {"action": "store_true"}), (("--offline",), {"action": "store_true"}), (("--timeout", "--http-timeout"), {"dest": "timeout", "type": float, "default": doctor_fleet.DEFAULT_TIMEOUT}), (("--smoke-timeout",), {"type": float, "default": fleet_exec.DEFAULT_SMOKE_TIMEOUT}), (("--state-file",), {"type": Path, "default": None}), (("--remind-after-hours",), {"type": float, "default": 0.0}), (("--github-issue", "--status-issue"), {"dest": "github_issue", "default": None}), (("--apply",), {"action": "store_true"}), (("--dry-run",), {"action": "store_true"}), (("--print-launchd-plist",), {"action": "store_true"}), (("--strict",), {"action": "store_true"}), (("--json",), {"action": "store_true"})):
        p.add_argument(*flags, **kw)
    args = p.parse_args(argv)
    try:
        if args.print_launchd_plist:
            print(render_launchd_plist(fleet_repos=args.fleet_repos, fleet_config=args.fleet_config, worker_host=args.worker_host, skip_worker=bool(args.skip_worker), runners_host=args.runners_host, cloud_gate_url=args.cloud_gate_url, target_version=args.target_version, providers=args.providers, skip_smoke=bool(args.skip_smoke), offline=bool(args.offline), timeout=float(args.timeout), smoke_timeout=float(args.smoke_timeout), state_file=args.state_file, remind_after_hours=float(args.remind_after_hours), github_issue=args.github_issue, apply=bool(args.apply), dry_run=bool(args.dry_run), strict=bool(args.strict)), end="")
            return 0
        payload = run_fleet_heartbeat(fleet_repos=args.fleet_repos, fleet_config=args.fleet_config, worker_host=args.worker_host, skip_worker=bool(args.skip_worker), runners_host=args.runners_host, cloud_gate_url=args.cloud_gate_url, target_version=args.target_version, providers=args.providers, skip_smoke=bool(args.skip_smoke), offline=bool(args.offline), timeout=float(args.timeout), smoke_timeout=float(args.smoke_timeout), state_file=args.state_file, remind_after_hours=float(args.remind_after_hours), github_issue=args.github_issue, apply=bool(args.apply), dry_run=bool(args.dry_run))
    except (ValueError, OSError, fleet_exec.RunnerError, file_locks.FileLockError) as exc:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "status": STATUS_FAIL, "error": str(exc)}, indent=2, sort_keys=True) if (args.json and not args.print_launchd_plist) else f"error: {exc}", file=sys.stdout if (args.json and not args.print_launchd_plist) else sys.stderr)
        return 1
    print(json.dumps(payload, indent=2, sort_keys=True) if args.json else render_heartbeat_text(payload), end="\n" if args.json else "")
    return 1 if (payload["status"] == STATUS_FAIL or (args.strict and payload["status"] == STATUS_WARN) or payload["notification"].get("error")) else 0
