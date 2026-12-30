"""Opt-in, fail-open, non-blocking metadata-only Cloud Gate telemetry emitter."""
from __future__ import annotations

import hashlib, json, logging, math, os, re, threading, time  # noqa: E401
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from typing import Any
from urllib import error as urlerror, parse as urlparse, request as urlrequest

from .. import audit_publication as publication
from ..cloud_client.bundle import UNSAFE_METADATA_VALUE_PATTERNS, validate_metadata_payload
from ..cloud_client.events import EVENT_SCHEMA, utc_now
from ..cloud_client.upload import INGEST_ONLY_RECEIPT_KEYS, build_event_upload_payload, nonneg_int, valid_ingest_receipt
from .audit_dispatch import SEVERITY_COUNT_KEYS, AuditVerdictPayload, _normalize_head_sha, _normalize_lane, _normalize_pr_number, _normalize_repo, sanitize_duration_seconds, sanitize_telemetry_effort, sanitize_telemetry_model

_LOGGER = logging.getLogger(__name__)
CLOUD_ENDPOINT_ENV, CLOUD_TOKEN_ENV = "CODE_MOWER_CLOUD_ENDPOINT", "CODE_MOWER_CLOUD_TOKEN"
CLOUD_TEAM_ID_ENV, CLOUD_INSTALL_ID_ENV = "CODE_MOWER_CLOUD_TEAM_ID", "CODE_MOWER_INSTALL_ID"
DEFAULT_MAX_QUEUE_SIZE, DEFAULT_HTTP_TIMEOUT_SECONDS, MAX_RESPONSE_BYTES = 256, 8.0, 65_536
_LOCALHOST_HOSTS, _ALLOWED_STATUSES = frozenset({"127.0.0.1", "localhost", "::1"}), frozenset({"pass", "blocked", "error"})
_ERROR_CODE_RE, _SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}\Z"), re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}\Z")

class _NoRedirectHandler(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:  # type: ignore[override]
        raise urlerror.HTTPError(req.full_url, code, "redirects disabled", headers, fp)

def _validate_endpoint(endpoint: str, *, allow_insecure_localhost: bool = False) -> str:
    raw = endpoint.strip() if isinstance(endpoint, str) else ""
    if not raw or "\\" in raw or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in raw): raise ValueError("endpoint must be a non-empty ASCII URL")  # noqa: E701
    parsed = urlparse.urlsplit(raw)
    try: port = parsed.port  # noqa: E701
    except ValueError as exc: raise ValueError("endpoint has an invalid port") from exc  # noqa: E701
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment or not parsed.hostname or port == 0 or parsed.netloc.endswith(":") or ".." in urlparse.unquote(parsed.path).split("/"):
        raise ValueError("endpoint has invalid authority, query, or path")
    if parsed.scheme == "https" or (parsed.scheme == "http" and allow_insecure_localhost and parsed.hostname.lower() in _LOCALHOST_HOSTS):
        return raw
    raise ValueError("endpoint must use https://")
def _sanitize_optional_id(raw: Any) -> str:
    cleaned = raw.strip() if isinstance(raw, str) else ""
    if not cleaned or not _SAFE_ID_RE.fullmatch(cleaned) or any(p.search(cleaned) for p in (*UNSAFE_METADATA_VALUE_PATTERNS, *publication.SECRET_OR_DENYLIST_PATTERNS)): return ""  # noqa: E701
    return cleaned

def _resolve_severity_counts(severity_counts: Mapping[str, int] | None, findings: tuple[Mapping[str, object], ...] | None, findings_truncated: bool) -> tuple[dict[str, int], str]:
    counts = {"p0": 0, "p1": 0, "p2": 0, "p3": 0}
    if isinstance(severity_counts, Mapping) and severity_counts:
        for key in SEVERITY_COUNT_KEYS:
            if type(val := severity_counts.get(key)) is int and val >= 0: counts[key.lower()] = val  # noqa: E701
        return counts, "structured"
    if findings is not None and not findings_truncated:
        for item in findings:
            if (sev := str(item.get("severity") or "").strip().lower()) in counts: counts[sev] += 1  # noqa: E701
        return counts, "findings"
    return counts, "unavailable"

def make_reviewer_run_event_id(*, repo_slug: str, pr_number: int, head_sha: str, lane_id: str, job_id: str | None = None, attempt: int | None = None, status: str = "", run_id: str | None = None) -> str:
    return f"cloud-gate-{hashlib.sha256('|'.join((repo_slug, str(pr_number), head_sha, lane_id, str(job_id or ''), '' if attempt is None else str(attempt), status, str(run_id or ''))).encode('utf-8')).hexdigest()[:24]}"

def build_reviewer_run_upload_payload(
    *, repo: str, pr_number: int, head_sha: str, lane: str, status: str, findings_count: int | None = None,
    severity_counts: Mapping[str, int] | None = None, findings: tuple[Mapping[str, object], ...] | None = None,
    findings_truncated: bool = False, duration_seconds: float | None = None, model: str | None = None,
    effort: str | None = None, error_code: str | None = None, job_id: str | None = None,
    attempt: int | None = None, run_id: str | None = None, team_id: str = "", install_id: str = "", created_at: str | None = None,
) -> dict[str, Any]:
    repo_slug, valid_pr, sha, lane_id = _normalize_repo(repo).lower(), _normalize_pr_number(pr_number), _normalize_head_sha(head_sha.strip().lower() if isinstance(head_sha, str) else ""), _normalize_lane(lane)
    norm_status = status.strip().lower() if isinstance(status, str) else ""
    if norm_status not in _ALLOWED_STATUSES or (findings_count is not None and (type(findings_count) is not int or findings_count < 0)):
        raise ValueError("invalid status or findings_count")
    safe_model, safe_effort, safe_duration = sanitize_telemetry_model(model), sanitize_telemetry_effort(effort), sanitize_duration_seconds(duration_seconds)
    safe_err = error_code.strip().lower() if norm_status == "error" and isinstance(error_code, str) and _ERROR_CODE_RE.fullmatch(error_code.strip().lower()) else None
    sev, sev_source = ({"p0": 0, "p1": 0, "p2": 0, "p3": 0}, "not_applicable") if norm_status == "error" else _resolve_severity_counts(severity_counts, findings, findings_truncated)
    truncated_uncounted = findings_truncated and sev_source == "unavailable" and (findings_count is None or (findings is not None and findings_count <= len(findings)))
    if norm_status == "error":
        eff_count: int | None = 0
    elif truncated_uncounted:
        eff_count = None
    elif findings_count is not None:
        eff_count = findings_count
    elif sev_source != "unavailable":
        eff_count = sum(sev.values())
    else:
        eff_count = None
    include_sev = norm_status == "error" or (sev_source != "unavailable" and eff_count is not None and sum(sev.values()) == eff_count)
    if not include_sev:
        sev_source = "unavailable"
    safe_team, safe_install = _sanitize_optional_id(team_id), _sanitize_optional_id(install_id)
    event: dict[str, Any] = {
        "schema": EVENT_SCHEMA, "event_type": "reviewer_run",
        "event_id": make_reviewer_run_event_id(repo_slug=repo_slug, pr_number=valid_pr, head_sha=sha, lane_id=lane_id, job_id=job_id, attempt=attempt, status=norm_status, run_id=run_id),
        "created_at": created_at or utc_now(), "repo_slug": repo_slug, "team_id": safe_team, "install_id": safe_install,
        "source": "cloud_gate", "provider": lane_id, "lens": "base", "status": norm_status,
        "tool": {"role": "reviewer", "name": lane_id, "tool_name": lane_id, "provider": lane_id, "integration": "cloud_gate", "lens": "base", "runtime_environment": "cloud_app", "source": "cloud_gate", **({"model": safe_model, "model_source": "worker_reported"} if safe_model is not None else {})},
        "metrics": {**({"finding_count": eff_count} if eff_count is not None else {}), **({"p0_count": sev["p0"], "p1_count": sev["p1"], "p2_count": sev["p2"], "p3_count": sev["p3"]} if include_sev else {}), **({"duration_seconds": safe_duration} if safe_duration is not None else {})},
        "dimensions": {"lane_id": lane_id, "pr_number": valid_pr, "head_sha": sha, "head_sha_short": sha[:12], "verdict": norm_status, "gate_mode": "cloud_app", "severity_count_source": sev_source, **({"finding_count_source": "unavailable"} if eff_count is None else {}), **({"findings_truncated": True} if findings_truncated else {}), **({"effort": safe_effort} if safe_effort is not None else {}), **({"error_code": safe_err} if safe_err is not None else {})},
    }
    return build_event_upload_payload(events=[event], repo_slug=repo_slug, team_id=safe_team, install_id=safe_install)

def _ingest_response_accepted(
    parsed: Any,
    *,
    event_count: int,
    sent_event_type_counts: Mapping[str, int] | None = None,
    sent_report_count: int | None = None,
    sent_report_kinds: frozenset[str] | None = None,
    sent_report_text_included: bool | None = None,
) -> bool:
    if not isinstance(parsed, dict) or parsed.get("ok") is not True or type(event_count) is not int or event_count < 0:
        return False
    if type(parsed.get("stored")) is bool or bool(set(parsed) & INGEST_ONLY_RECEIPT_KEYS):
        return valid_ingest_receipt(
            parsed,
            sent_event_count=event_count,
            sent_event_type_counts=sent_event_type_counts,
            sent_report_count=sent_report_count,
            sent_report_kinds=sent_report_kinds,
            sent_report_text_included=sent_report_text_included,
        )
    if "error" in parsed and parsed["error"] not in (None, ""):
        return False
    if "errors" in parsed and parsed["errors"] not in (None, []):
        return False
    for rej_key in ("rejected", "rejected_count", "failed", "failed_count", "dropped", "dropped_count"):
        if rej_key in parsed and parsed[rej_key] not in (None, []):
            if nonneg_int(parsed[rej_key]) != 0:
                return False
    dup_vals: list[int] = []
    for dup_key in ("duplicate", "duplicates", "duplicate_count", "deduplicated"):
        if dup_key in parsed:
            if (n := nonneg_int(parsed[dup_key])) is None:
                return False
            dup_vals.append(n)
    if len(set(dup_vals)) > 1:
        return False
    dup_count = dup_vals[0] if dup_vals else 0
    acc_vals: list[int] = []
    for acc_key in ("accepted", "accepted_count", "stored"):
        if acc_key in parsed:
            if (n := nonneg_int(parsed[acc_key])) is None:
                return False
            acc_vals.append(n)
    if len(set(acc_vals)) > 1:
        return False
    if event_count > 0:
        return bool(acc_vals) and (acc_vals[0] + dup_count == event_count)
    return (not acc_vals or acc_vals[0] == 0) and dup_count == 0

class CloudGateTelemetryEmitter:
    """Bounded, non-blocking background uploader for Cloud Gate reviewer_run events."""

    def __init__(self, endpoint: str, token: str, *, team_id: str = "", install_id: str = "", max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE, timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS, allow_insecure_localhost: bool = False) -> None:
        if type(max_queue_size) is not int or max_queue_size <= 0 or isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("max_queue_size and timeout_seconds must be positive")
        tok = token.strip() if isinstance(token, str) else ""
        if not tok or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in tok): raise ValueError("token must be printable ASCII without whitespace")  # noqa: E701
        self.endpoint, self._token = _validate_endpoint(endpoint, allow_insecure_localhost=allow_insecure_localhost), tok
        self.team_id, self.install_id = _sanitize_optional_id(team_id), _sanitize_optional_id(install_id)
        self._max_queue_size, self._timeout, self._opener = max_queue_size, float(timeout_seconds), urlrequest.build_opener(_NoRedirectHandler())
        self._cond, self._queue, self._thread, self._closed = threading.Condition(), deque(), None, False
        self._in_flight = self._enqueued = self._sent = self._failed = self._dropped = 0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, allow_insecure_localhost: bool = False) -> CloudGateTelemetryEmitter | None:
        src = os.environ if env is None else env
        endpoint, token = str(src.get(CLOUD_ENDPOINT_ENV) or "").strip(), str(src.get(CLOUD_TOKEN_ENV) or "").strip()
        if not endpoint or not token: return None  # noqa: E701
        try:
            return cls(endpoint, token, team_id=str(src.get(CLOUD_TEAM_ID_ENV) or ""), install_id=str(src.get(CLOUD_INSTALL_ID_ENV) or ""), allow_insecure_localhost=allow_insecure_localhost)
        except ValueError as exc:
            _LOGGER.warning("Cloud Gate telemetry disabled due to invalid configuration (%s)", exc)
            return None

    def enqueue(self, upload_payload: Mapping[str, Any]) -> bool:
        try:
            payload = dict(upload_payload)
            validate_metadata_payload(payload)
        except Exception as exc:
            with self._cond: self._dropped += 1  # noqa: E701
            _LOGGER.warning("Cloud Gate telemetry payload rejected (%s)", type(exc).__name__)
            return False
        with self._cond:
            if self._closed or len(self._queue) >= self._max_queue_size:
                self._dropped += 1
                return False
            self._queue.append(payload); self._enqueued += 1  # noqa: E702
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="cm-cloud-telemetry", daemon=True)
                self._thread.start()
            self._cond.notify()
            return True

    def _emit_event(self, **kwargs: Any) -> bool:
        try: payload = build_reviewer_run_upload_payload(team_id=self.team_id, install_id=self.install_id, **kwargs)  # noqa: E701
        except Exception as exc:
            with self._cond: self._dropped += 1  # noqa: E701
            _LOGGER.warning("Cloud Gate telemetry event skipped (%s)", type(exc).__name__)
            return False
        return self.enqueue(payload)
    def emit_verdict(self, verdict: AuditVerdictPayload, *, job_id: str | None = None, attempt: int | None = None, run_id: str | None = None) -> bool:
        return self._emit_event(repo=verdict.repo, pr_number=verdict.pr_number, head_sha=verdict.head_sha, lane=verdict.lane, status=verdict.verdict, findings_count=verdict.findings_count, severity_counts=verdict.severity_counts, findings=verdict.findings, findings_truncated=verdict.findings_truncated, duration_seconds=verdict.duration_seconds, model=verdict.model, effort=verdict.effort, job_id=job_id or verdict.digest[:16], attempt=attempt, run_id=run_id)
    def emit_infra_error(self, *, repo: str, pr_number: int, head_sha: str, lane: str, error_code: str, job_id: str | None = None, attempt: int | None = None, run_id: str | None = None) -> bool:
        return self._emit_event(repo=repo, pr_number=pr_number, head_sha=head_sha, lane=lane, status="error", findings_count=0, error_code=error_code, job_id=job_id, attempt=attempt, run_id=run_id)
    def _post(self, payload: Mapping[str, Any]) -> bool:
        try:
            body = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
            req = urlrequest.Request(self.endpoint, data=body, method="POST", headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "code-mower-cloud-gate-telemetry"})
            with self._opener.open(req, timeout=self._timeout) as resp:
                status = getattr(resp, "status", None) or (resp.getcode() if callable(getattr(resp, "getcode", None)) else None)
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if type(status) is not int or not (200 <= status < 300):
                    _LOGGER.warning("Cloud Gate telemetry upload returned HTTP %s", status)
                    return False
                if len(raw) > MAX_RESPONSE_BYTES:
                    _LOGGER.warning("Cloud Gate telemetry upload response exceeded size limit (HTTP %s)", status)
                    return False
                if raw.strip():
                    parsed = json.loads(raw.decode("utf-8"))
                    events_val = payload.get("events")
                    event_count = len(events_val) if isinstance(events_val, list) else 0
                    type_counts: dict[str, int] = {}
                    if isinstance(events_val, list):
                        for ev in events_val:
                            if isinstance(ev, Mapping) and isinstance(et := ev.get("event_type"), str) and et.strip():
                                type_counts[et.strip()] = type_counts.get(et.strip(), 0) + 1
                    reports_val = payload.get("reports")
                    report_count = len(reports_val) if isinstance(reports_val, list) else 0
                    report_kinds = frozenset(k for r in (reports_val if isinstance(reports_val, list) else ()) if isinstance(r, Mapping) and isinstance(rk := r.get("kind"), str) and (k := rk.strip()))
                    if not _ingest_response_accepted(
                        parsed,
                        event_count=event_count,
                        sent_event_type_counts=type_counts if sum(type_counts.values()) == event_count else None,
                        sent_report_count=report_count,
                        sent_report_kinds=report_kinds,
                        sent_report_text_included=payload.get("upload_mode") == "reports_included",
                    ):
                        _LOGGER.warning("Cloud Gate telemetry upload rejected (HTTP %s)", status)
                        return False
                    return True
                if status == 204:
                    return True
                _LOGGER.warning("Cloud Gate telemetry upload returned empty body (HTTP %s)", status)
                return False
        except urlerror.HTTPError as exc:
            with suppress(Exception): exc.close()  # noqa: E701
            _LOGGER.warning("Cloud Gate telemetry upload failed with HTTP %s", exc.code)
        except Exception as exc: _LOGGER.warning("Cloud Gate telemetry upload failed (%s)", type(exc).__name__)  # noqa: E701
        return False
    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._closed: self._cond.wait()  # noqa: E701
                if not self._queue and self._closed: return  # noqa: E701
                payload = self._queue.popleft(); self._in_flight += 1  # noqa: E702
            try: ok = self._post(payload)  # noqa: E701
            except Exception as exc:
                _LOGGER.warning("Cloud Gate telemetry worker error (%s)", type(exc).__name__)
                ok = False
            with self._cond:
                self._sent += int(ok); self._failed += int(not ok); self._in_flight -= 1  # noqa: E702
                if not self._queue and self._in_flight == 0: self._cond.notify_all()  # noqa: E701
    def flush(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while self._queue or self._in_flight > 0:
                if (remaining := deadline - time.monotonic()) <= 0: return False  # noqa: E701
                self._cond.wait(timeout=remaining)
            return True
    def close(self, timeout: float = 5.0) -> bool:
        with self._cond:
            self._closed = True; self._cond.notify_all(); thread = self._thread  # noqa: E702
        if thread is None: return True  # noqa: E701
        thread.join(timeout=max(0.0, float(timeout)))
        return not thread.is_alive()
    def stats(self) -> dict[str, int]:
        with self._cond: return {"enqueued": self._enqueued, "sent": self._sent, "failed": self._failed, "dropped": self._dropped, "queued": len(self._queue), "in_flight": self._in_flight}  # noqa: E701
_DEFAULT_LOCK = threading.Lock()
_DEFAULT_KEY: tuple[str, str, str, str] | None = None
_DEFAULT_EMITTER: CloudGateTelemetryEmitter | None = None
def get_default_emitter() -> CloudGateTelemetryEmitter | None:
    global _DEFAULT_KEY, _DEFAULT_EMITTER
    key = tuple(os.environ.get(k, "").strip() for k in (CLOUD_ENDPOINT_ENV, CLOUD_TOKEN_ENV, CLOUD_TEAM_ID_ENV, CLOUD_INSTALL_ID_ENV))
    with _DEFAULT_LOCK:
        if key == _DEFAULT_KEY: return _DEFAULT_EMITTER  # noqa: E701
        old, _DEFAULT_KEY, _DEFAULT_EMITTER = _DEFAULT_EMITTER, key, CloudGateTelemetryEmitter.from_env(os.environ)
        emitter = _DEFAULT_EMITTER
    if old is not None: old.close(timeout=0.0)  # noqa: E701
    return emitter
def reset_default_emitter(*, timeout: float = 1.0) -> None:
    global _DEFAULT_KEY, _DEFAULT_EMITTER
    with _DEFAULT_LOCK: old, _DEFAULT_KEY, _DEFAULT_EMITTER = _DEFAULT_EMITTER, None, None  # noqa: E701
    if old is not None: old.close(timeout=timeout)  # noqa: E701
