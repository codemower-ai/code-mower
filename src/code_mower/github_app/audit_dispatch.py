"""Exact-head audit dispatch claims and metadata-only GitHub publication."""
import math
import os
import re
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import asdict, astuple, dataclass
from pathlib import Path
from types import MappingProxyType
from urllib.parse import unquote, urlsplit
from .. import audit_publication as publication, vendor_families as vendors
from .auth import GitHubAppAuthError, normalize_repo_slug
from .dispatcher import _utc_iso

AUDIT_STATUS_PREFIX = "code-mower/audit/"
AUDIT_DISPATCH_SCHEMA, AUDIT_VERDICT_SCHEMA = "code_mower.githubAppAuditDispatch.v1", "code_mower.githubAppAuditVerdict.v1"
ALLOWED_AUDIT_VERDICTS = frozenset({"pass", "blocked"})
ALLOWED_AUDIT_EFFORTS = frozenset({"low", "medium", "high"})
SEVERITY_COUNT_KEYS = ("P0", "P1", "P2", "P3")
MAX_AUDIT_DURATION_SECONDS = 86_400.0
_TELEMETRY_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_CLOUD_TOKEN_PREFIX_RE = re.compile(r"cmw_(?:live|test)_", re.IGNORECASE)
def sanitize_duration_seconds(raw) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)): return None  # noqa: E701
    val = float(raw)
    return round(val, 3) if math.isfinite(val) and 0.0 <= val <= MAX_AUDIT_DURATION_SECONDS else None
def sanitize_telemetry_model(raw) -> str | None:
    cleaned = raw.strip() if isinstance(raw, str) else ""
    if not cleaned or not _TELEMETRY_MODEL_RE.fullmatch(cleaned) or _CLOUD_TOKEN_PREFIX_RE.search(cleaned): return None  # noqa: E701
    return None if any(pattern.search(cleaned) for pattern in publication.SECRET_OR_DENYLIST_PATTERNS) else cleaned
def sanitize_telemetry_effort(raw) -> str | None:
    return cleaned if isinstance(raw, str) and (cleaned := raw.strip().lower()) in ALLOWED_AUDIT_EFFORTS else None
def sanitize_severity_counts(raw, *, case_insensitive: bool = False) -> dict[str, int] | None:
    if not isinstance(raw, Mapping) or not raw: return None  # noqa: E701
    normalized = {key: 0 for key in SEVERITY_COUNT_KEYS}
    for key, val in raw.items():
        norm_key = (key.upper() if case_insensitive else key) if isinstance(key, str) else ""
        if norm_key not in normalized or type(val) is not int or not (0 <= val <= 1_000_000): return None  # noqa: E701
        normalized[norm_key] = val
    return normalized
DEFAULT_LEDGER_MAX_ENTRIES, DEFAULT_LEDGER_TTL_SECONDS = 10_000, 86_400.0
MAX_STATUS_DESCRIPTION_CHARS, MAX_LEDGER_STATE_BYTES = 140, 2 * 1024 * 1024
MAX_FIX_HINT_CHARS, MAX_CHECK_RUN_TEXT_CHARS, MAX_CHECK_RUN_ANNOTATIONS = 200, 65_535, 50
_LEDGER_SCHEMA = "code_mower.auditDispatchLedger.v1"
_SUMMARY_PROSE_RE = re.compile(r"[|`]|\b(?:def|class|function) \w+[:(]|\b(?:print|console\.log)\(")
_ANNOTATION_LEVELS = {"P0": "failure", "P1": "failure", "P2": "warning", "P3": "notice"}
_ALLOWED_FINDING_KEYS = publication.FINDING_FIELDS | {"fix_hint"}

class AuditDispatchError(ValueError): ...
def _require(valid, field, value=None):
    if not valid:
        raise AuditDispatchError(f"Invalid {field}")
    return value
@contextmanager
def _guard(field, *errors):
    try:
        yield
    except errors:
        raise AuditDispatchError(f"Invalid {field}") from None
def _normalize_repo(repo):
    with _guard("repo", GitHubAppAuthError):
        return normalize_repo_slug(repo if isinstance(repo, str) else "")
def _normalize_pr_number(pr_number) -> int: return _require(publication.positive(pr_number), "pr_number", pr_number)
def _normalize_head_sha(head_sha) -> str: return _require(isinstance(head_sha, str) and publication.SHA.fullmatch(head_sha), "head_sha", head_sha)
def _normalize_lane(lane) -> str:
    lane = vendors.canonicalize_lane_alias(lane)
    return _require(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", lane), "lane", lane)
def _lanes(values):
    _require(isinstance(values, Iterable) and not isinstance(values, (str, bytes)), "lane collection")
    return dict.fromkeys(map(_normalize_lane, values))

@dataclass(frozen=True)
class AuditDispatchKey:
    repo: str
    pr_number: int
    head_sha: str
    lane: str
    def __post_init__(self):
        object.__setattr__(self, "repo", _normalize_repo(self.repo))
        _normalize_pr_number(self.pr_number)
        _normalize_head_sha(self.head_sha)
        object.__setattr__(self, "lane", _normalize_lane(self.lane))
    def storage_key(self) -> str: return f"{self.repo}#{self.pr_number}@{self.head_sha}:{self.lane}"
    def dispatch_id(self) -> str: return "audit-dispatch-" + publication.digest(self.storage_key())[:20]

class IdempotentAuditDispatchLedger:
    def __init__(self, *, max_entries=DEFAULT_LEDGER_MAX_ENTRIES, ttl_seconds=DEFAULT_LEDGER_TTL_SECONDS, clock=time.time):
        _require(type(max_entries) is int and max_entries > 0, "max_entries")
        _require(type(ttl_seconds) in (int, float) and 0 < ttl_seconds < math.inf, "ttl_seconds")
        self._limit, self._ttl, self._clock = max_entries, ttl_seconds, clock
        self._lock, self._oldest = threading.Lock(), -math.inf
        self._entries: OrderedDict[AuditDispatchKey, float] = OrderedDict()
    def _prune_and_touch(self, key=None):
        now = self._clock()
        _require(type(now) in (int, float) and math.isfinite(now), "clock")
        if now - self._oldest >= self._ttl:
            self._entries = OrderedDict((k, ts) for k, ts in self._entries.items() if now - ts < self._ttl)
            self._oldest = min(self._entries.values(), default=now)
        if key in self._entries:
            self._entries.move_to_end(key)
        return now
    def has_dispatched(self, key: AuditDispatchKey) -> bool:
        with self._lock:
            self._prune_and_touch(key)
            return key in self._entries
    def try_claim(self, key: AuditDispatchKey, *, force_retry: bool = False) -> bool:
        _require(type(key) is AuditDispatchKey and type(force_retry) is bool, "claim")
        with self._lock:
            now = self._prune_and_touch(key)
            if key in self._entries and not force_retry:
                return False
            self._entries[key] = now
            if len(self._entries) > self._limit:
                self._entries.popitem(last=False)
            return True
    def release(self, key: AuditDispatchKey) -> None:
        with self._lock:
            self._entries.pop(key, None)
    def save_json(self, path: str | Path) -> None:
        with self._lock:
            self._prune_and_touch()
            data = publication.canonical({"schema": _LEDGER_SCHEMA, "entries": [(*astuple(k), t) for k, t in self._entries.items()]})
            _require(len(data) <= MAX_LEDGER_STATE_BYTES and not Path(path).is_symlink(), "ledger target")
            with tempfile.NamedTemporaryFile(dir=Path(path).parent, delete_on_close=False) as tmp:
                os.chmod(tmp.name, 0o600)
                tmp.write(data.encode("ascii"))
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(tmp.name, path)
    def load_json(self, path: str | Path) -> int:
        with self._lock, _guard("ledger state", OSError, ValueError, OverflowError):
            with open(path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)) as src:
                info = os.fstat(src.fileno())
                _require(stat.S_ISREG(info.st_mode) and info.st_size <= MAX_LEDGER_STATE_BYTES, "ledger file")
                data = publication.decode(src.read(MAX_LEDGER_STATE_BYTES + 1).decode(), MAX_LEDGER_STATE_BYTES)
            rows = data.pop("entries", None) if isinstance(data, dict) else None
            _require(data == {"schema": _LEDGER_SCHEMA} and isinstance(rows, list), "ledger schema")
            now, entries = self._clock(), {}
            for row in rows:
                _require(isinstance(row, list) and len(row) == 5, "entry")
                key, ts = AuditDispatchKey(*row[:4]), row[4]
                _require(type(ts) in (int, float) and math.isfinite(ts) and ts <= now, "timestamp")
                if now - ts < self._ttl:
                    entries[key] = ts
            self._entries = OrderedDict(list(entries.items())[-self._limit:])
            self._oldest = min(self._entries.values(), default=now)
            return len(self._entries)

@dataclass(frozen=True)
class AuditDispatchRequest:
    dispatch_id: str
    repo: str
    pr_number: int
    head_sha: str
    lane: str
    enqueued_at: str
    force_retry: bool = False
    schema: str = AUDIT_DISPATCH_SCHEMA
    @property
    def key(self) -> AuditDispatchKey: return AuditDispatchKey(self.repo, self.pr_number, self.head_sha, self.lane)
    def to_dict(self) -> dict:
        _require(self.schema == AUDIT_DISPATCH_SCHEMA and self.dispatch_id == self.key.dispatch_id()
                 and isinstance(self.enqueued_at, str) and type(self.force_retry) is bool, "dispatch request")
        return asdict(self)

def plan_lane_audit_dispatches(repo, pr_number, head_sha, required_lanes, existing_verdicts=None, ledger=None, *,
                               excluded_vendors=(), force_retry=False, claim=True, now=None) -> tuple[AuditDispatchRequest, ...]:
    """The caller supplies verdicts for this exact head only."""
    identity = _normalize_repo(repo), _normalize_pr_number(pr_number), _normalize_head_sha(head_sha)
    _require(type(claim) is bool and type(force_retry) is bool, "dispatch flags")
    _require(isinstance(excluded_vendors, Iterable) and not isinstance(excluded_vendors, (str, bytes)), "excluded_vendors")
    excluded = {token for v in excluded_vendors for token in (_normalize_lane(v), vendors.normalize_vendor_token(v))}
    _require(existing_verdicts is None or isinstance(existing_verdicts, Mapping), "existing_verdicts")
    published, requests = set(), []
    for lane, value in (existing_verdicts or {}).items():
        lane = _normalize_lane(lane)
        _require(isinstance(value, str) and value.strip().lower() in ALLOWED_AUDIT_VERDICTS | {"pending"}, "verdict")
        if value.strip().lower() != "pending":
            published.add(lane)
    with _guard("now", OverflowError, OSError, ValueError):
        _require(now is None or (type(now) in (int, float) and math.isfinite(now)), "now")
        stamp = _utc_iso(time.time() if now is None else now)
    for lane in _lanes(required_lanes):
        if lane in published or any(vendors.same_vendor_family(lane, ex) for ex in excluded):
            continue
        key = AuditDispatchKey(*identity, lane)
        if ledger is None or (ledger.try_claim(key, force_retry=force_retry) if claim else force_retry or not ledger.has_dispatched(key)):
            requests.append(AuditDispatchRequest(key.dispatch_id(), *identity, lane, stamp, force_retry))
    return tuple(requests)

def _normalize_verdict_findings(raw_findings) -> tuple[Mapping[str, object], ...] | None:
    if raw_findings is None:
        return None
    _require(isinstance(raw_findings, (list, tuple)) and len(raw_findings) <= publication.MAX_FINDINGS, "findings")
    core_items, normalized = [], []
    for item in raw_findings:
        _require(isinstance(item, Mapping) and publication.FINDING_FIELDS <= set(item) <= _ALLOWED_FINDING_KEYS, "findings")
        core = {key: item[key] for key in publication.FINDING_FIELDS}
        core_items.append(core)
        entry = dict(core)
        if "fix_hint" in item:
            hint = item["fix_hint"]
            _require(
                isinstance(hint, str)
                and 1 <= len(hint) <= MAX_FIX_HINT_CHARS
                and hint == hint.strip()
                and all(32 <= ord(ch) <= 126 for ch in hint)
                and not _SUMMARY_PROSE_RE.search(hint)
                and not publication.contains_unsafe_finding_text(hint),
                "fix_hint",
            )
            entry["fix_hint"] = hint
        normalized.append(MappingProxyType(entry))
    with _guard("findings", publication.Refused, ValueError):
        publication.validate_findings(core_items)
    return tuple(normalized)

@dataclass(frozen=True)
class AuditVerdictPayload(AuditDispatchKey):
    verdict: str
    digest: str
    summary: str
    findings_count: int | None = None
    target_url: str | None = None
    schema: str = AUDIT_VERDICT_SCHEMA
    findings: tuple[Mapping[str, object], ...] | None = None
    findings_truncated: bool = False
    duration_seconds: float | None = None
    model: str | None = None
    effort: str | None = None
    severity_counts: Mapping[str, int] | None = None
    def __post_init__(self):
        super().__post_init__()
        _require(self.schema == AUDIT_VERDICT_SCHEMA, "schema")
        _require(isinstance(self.verdict, str) and self.verdict.strip().lower() in ALLOWED_AUDIT_VERDICTS, "verdict")
        object.__setattr__(self, "verdict", self.verdict.strip().lower())
        _require(isinstance(self.digest, str) and publication.DIGEST.fullmatch(self.digest), "digest")
        s, count, url = self.summary, self.findings_count, self.target_url
        _require(isinstance(s, str) and re.fullmatch(r"[ -~]{1,240}", s) and s == s.strip()
                 and not _SUMMARY_PROSE_RE.search(s) and not publication.contains_unsafe_finding_text(s), "summary")
        _require(count is None or type(count) is int and 0 <= count <= 1_000_000, "findings_count")
        _require(type(self.findings_truncated) is bool, "findings_truncated")
        norm_findings = _normalize_verdict_findings(self.findings)
        _require(norm_findings is not None or not self.findings_truncated, "findings_truncated")
        _require(norm_findings is None or count is None or count >= len(norm_findings), "findings_count")
        object.__setattr__(self, "findings", norm_findings)
        if self.duration_seconds is not None:
            norm_dur = sanitize_duration_seconds(self.duration_seconds)
            object.__setattr__(self, "duration_seconds", _require(norm_dur is not None, "duration_seconds", norm_dur))
        if self.model is not None:
            _require(isinstance(self.model, str) and self.model == self.model.strip() and sanitize_telemetry_model(self.model) == self.model, "model")
        if self.effort is not None:
            norm_effort = sanitize_telemetry_effort(self.effort)
            object.__setattr__(self, "effort", _require(norm_effort is not None, "effort", norm_effort))
        if self.severity_counts is not None:
            norm_sev = sanitize_severity_counts(self.severity_counts)
            object.__setattr__(self, "severity_counts", MappingProxyType(_require(norm_sev is not None, "severity_counts", norm_sev)))
        if url is not None:
            _require(isinstance(url, str) and len(url) <= 512 and re.fullmatch(r"https://[!-~]+", url) and "\\" not in url, "target_url")
            with _guard("target_url", ValueError):
                parsed, decoded = urlsplit(url), unquote(url, errors="strict")
                _require(parsed.hostname and parsed.username is None and parsed.port != 0 and not parsed.netloc.endswith(":") and len(parsed.hostname) <= 253
                         and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in parsed.hostname.split(".")), "host")
            _require(not re.search(r"(?i)(?:token|key|secret|password|passwd|auth|credential|sig|signature)\s*[:=]", decoded)
                     and not any(pattern.search(decoded) for pattern in publication.SECRET_OR_DENYLIST_PATTERNS)
                     and not publication.contains_unsafe_finding_text(re.sub(r"[/#?&=]", " ", decoded)), "target_url")
    @property
    def status_context(self) -> str: return AUDIT_STATUS_PREFIX + self.lane
    def __hash__(self) -> int:
        findings_key = None if self.findings is None else tuple(tuple(sorted(item.items())) for item in self.findings)
        sev_key = None if self.severity_counts is None else tuple((k, self.severity_counts[k]) for k in SEVERITY_COUNT_KEYS)
        return hash((self.repo, self.pr_number, self.head_sha, self.lane, self.verdict, self.digest, self.summary, self.findings_count, self.target_url, self.schema, findings_key, self.findings_truncated, self.duration_seconds, self.model, self.effort, sev_key))
    def to_commit_status_payload(self) -> dict:
        description = f"{self.verdict} {self.digest[:12]} - {self.summary}"
        return {"context": self.status_context, "state": "success" if self.verdict == "pass" else "failure",
                "description": description[:MAX_STATUS_DESCRIPTION_CHARS].rstrip(), **({"target_url": self.target_url} if self.target_url else {})}
    def _render_findings_text(self) -> str:
        items = self.findings or ()
        has_hint = any("fix_hint" in item for item in items)
        rows = [
            "### Findings",
            "",
            "| ID | Severity | File | Line | Title | Fix Hint |" if has_hint else "| ID | Severity | File | Line | Title |",
            "| --- | --- | --- | --- | --- | --- |" if has_hint else "| --- | --- | --- | --- | --- |",
        ]
        for item in items:
            base = f"| {item['finding_id']} | {item['severity']} | `{item['file']}` | {item['line']} | {item['title']} |"
            rows.append(f"{base} {item.get('fix_hint') or '-'} |" if has_hint else base)
        is_truncated = self.findings_truncated or (self.findings_count is not None and self.findings_count > len(items))
        if is_truncated:
            total = self.findings_count if (self.findings_count is not None and self.findings_count > len(items)) else f"{len(items)}+"
            rows.extend(["", f"Showing {len(items)} of {total} findings (truncated)."])
        text = "\n".join(rows)
        return text if len(text) <= MAX_CHECK_RUN_TEXT_CHARS else text[: MAX_CHECK_RUN_TEXT_CHARS - 3].rstrip() + "..."
    def _build_check_run_annotations(self) -> list[dict]:
        annotations = []
        for item in (self.findings or ())[:MAX_CHECK_RUN_ANNOTATIONS]:
            if item["file"] == publication.REDACTED_PATH or item["line"] < 1:
                continue
            message = f"{item['title']}\nFix hint: {item['fix_hint']}" if item.get("fix_hint") else item["title"]
            annotations.append({
                "path": item["file"],
                "start_line": item["line"],
                "end_line": item["line"],
                "annotation_level": _ANNOTATION_LEVELS[item["severity"]],
                "title": f"[{item['severity']}] {item['finding_id']}",
                "message": message,
            })
        return annotations
    def to_check_run_payload(self) -> dict:
        title = f"PR #{self.pr_number} {self.lane} audit - {self.verdict}"
        count = "" if self.findings_count is None else f" Findings: {self.findings_count}."
        output: dict[str, object] = {"title": title, "summary": f"{title}.{count} Digest: {self.digest}\n\n{self.summary}"}
        if self.verdict != "pass" and self.findings:
            output["text"] = self._render_findings_text()
            annotations = self._build_check_run_annotations()
            if annotations:
                output["annotations"] = annotations
        return {"name": self.status_context, "head_sha": self.head_sha, "status": "completed",
                "conclusion": "success" if self.verdict == "pass" else "failure", "output": output,
                **({"details_url": self.target_url} if self.target_url else {})}

def validate_cloud_audit_publication_payload(raw_payload, *, trusted_lanes, expected_repo,
                                             expected_pr_number=None, expected_head_sha=None, ledger=None) -> AuditVerdictPayload:
    with _guard("audit verdict payload", TypeError, ValueError):
        payload = AuditVerdictPayload(**raw_payload) if isinstance(raw_payload, Mapping) else None
    _require(payload and payload.repo == _normalize_repo(expected_repo) and payload.lane in _lanes(trusted_lanes), "repo or trusted lane")
    _require(expected_pr_number is None or payload.pr_number == _normalize_pr_number(expected_pr_number), "pr_number")
    _require(expected_head_sha is None or payload.head_sha == _normalize_head_sha(expected_head_sha), "head_sha")
    if ledger is not None:
        key = AuditDispatchKey(payload.repo, payload.pr_number, payload.head_sha, payload.lane)
        _require(isinstance(ledger, IdempotentAuditDispatchLedger) and ledger.has_dispatched(key), "dispatch claim")
    return payload
