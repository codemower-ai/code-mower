"""Durable SQLite audit job queue, worker heartbeats, and repo policy store."""
from __future__ import annotations

import errno, hashlib, hmac, json, math, os, re, secrets, sqlite3, stat, sys, threading, time  # noqa: E401
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .. import audit_publication as publication, decisions as cm_decisions, vendor_families as vendors
from .audit_dispatch import AuditDispatchError, AuditDispatchKey, AuditVerdictPayload
from .auth import GitHubAppAuthError, normalize_repo_allowlist_entry, normalize_repo_slug
from .policy_parity import parse_repo_policy_projection
from .profiles import is_owner_wildcard

SCHEMA_VERSION, BUSY_TIMEOUT_MS, DEFAULT_LEASE_TTL_SECONDS, DEFAULT_MAX_INFRA_RETRIES, DEFAULT_WORKER_STALE_SECONDS = 1, 5000, 90.0, 1, 120.0
MAX_WAIT_SECONDS, MAX_POLICY_BYTES, _SUPERSEDED_TTL, _CROSS_CONN_POLL_SECONDS = 30.0, 128 * 1024, 86_400.0, 0.25
_JOB_STATUSES, _SIDECARS = ("queued", "leased", "completed", "superseded", "failed"), ("-wal", "-shm", "-journal")
_LANE_HEALTH_STATES = frozenset({"healthy", "degraded", "unavailable", "unknown"})
_MAX_LANE_HEALTH_ENTRIES = 16
_LANE_RE, _PRINTABLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z"), re.compile(r"^[ -~]+\Z")
_ERROR_CODE_RE, _WORKER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,47}\Z"), re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_DRAIN_TOKEN_RE, _DRAIN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}\Z"), re.compile(r"^[0-9a-f]{16}\Z")
CONTROL_PLANE_RESOLVE_TARGETS = frozenset({"protected_path", "pr_size", "test_integrity"})
MAX_CONTROL_PLANE_ACTOR_CHARS, MAX_CONTROL_PLANE_NOTE_CHARS = 120, 500
MAX_CONTROL_PLANE_WAIVES = cm_decisions.MAX_DECISION_RENDERED
_CONTROL_PLANE_SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
_CONTROL_PLANE_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_CONTROL_PLANE_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}\Z")
_CONTROL_PLANE_DECISION_COLUMNS = frozenset({"repo", "pr_number", "head_sha", "decision_key", "actor", "resolves_json", "waives_json", "note", "created_at"})
GLOBAL_DRAIN_TARGET = "*"
_DRAIN_COLUMNS = frozenset({"worker_id", "reason", "requested_at", "requested_by"})
_REQUIRED_COLUMNS: dict[str, frozenset[str]] = {
    "audit_jobs": frozenset({"dispatch_id", "repo", "pr_number", "head_sha", "lane", "status", "lease_token", "worker_id", "leased_at", "lease_expires_at", "attempts", "infra_retries", "verdict", "digest", "summary", "findings_count", "error_code", "created_at", "updated_at"}),
    "worker_heartbeats": frozenset({"worker_id", "version", "lanes_json", "host", "last_seen_at", "active_jobs", "status"}),
    "repo_policies": frozenset({"repo", "policy_json", "updated_at", "updated_by"}),
    "superseded_leases": frozenset({"token_hash", "worker_id", "superseded_at"}),
    "pr_lane_heads": frozenset({"repo", "pr_number", "lane", "head_sha", "observed_at"}),
}
_PUB_TABLE_SQL = "CREATE TABLE IF NOT EXISTS audit_job_publications (lease_token TEXT PRIMARY KEY, worker_id TEXT NOT NULL, reserved_at REAL NOT NULL, expires_at REAL NOT NULL)"
_P2_FOLLOWUP_TABLE_SQL = "CREATE TABLE IF NOT EXISTS p2_followup_claims (repo TEXT NOT NULL, pr_number INTEGER NOT NULL CHECK (pr_number >= 1), head_sha TEXT NOT NULL, findings_digest TEXT NOT NULL, claim_token TEXT NOT NULL, issue_number INTEGER, comment_id INTEGER, expires_at REAL NOT NULL, PRIMARY KEY (repo, pr_number, head_sha, findings_digest))"
_DRAIN_TABLE_SQL = "CREATE TABLE IF NOT EXISTS worker_drain_state (worker_id TEXT PRIMARY KEY, reason TEXT NOT NULL DEFAULT '', requested_at REAL NOT NULL, requested_by TEXT NOT NULL DEFAULT '', drain_token TEXT NOT NULL DEFAULT '')"
_STEWARD_COMMENT_TABLE_SQL = "CREATE TABLE IF NOT EXISTS steward_ci_comment_claims (repo TEXT NOT NULL, pr_number INTEGER NOT NULL CHECK (pr_number >= 1), claim_token TEXT NOT NULL, comment_id INTEGER, expires_at REAL NOT NULL, last_written_at REAL NOT NULL DEFAULT 0, claim_snapshot_ts REAL NOT NULL DEFAULT 0, last_finished_at REAL NOT NULL DEFAULT 0, PRIMARY KEY (repo, pr_number))"
_STEWARD_UPDATE_TABLE_SQL = "CREATE TABLE IF NOT EXISTS steward_branch_updates (repo TEXT NOT NULL, pr_number INTEGER NOT NULL CHECK (pr_number >= 1), head_sha TEXT NOT NULL, updated_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'completed')), expires_at REAL NOT NULL DEFAULT 0, PRIMARY KEY (repo, pr_number, head_sha))"
_CONTROL_PLANE_DECISIONS_TABLE_SQL = "CREATE TABLE IF NOT EXISTS control_plane_decisions (repo TEXT NOT NULL, pr_number INTEGER NOT NULL CHECK (pr_number >= 1), head_sha TEXT NOT NULL, decision_key TEXT NOT NULL, actor TEXT NOT NULL, resolves_json TEXT NOT NULL, waives_json TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, PRIMARY KEY (repo, pr_number, head_sha, decision_key))"
_DRAIN_TOKEN_TRIGGER_SQL = "CREATE TRIGGER IF NOT EXISTS trg_worker_drain_clear_stale_token AFTER UPDATE OF reason, requested_at, requested_by ON worker_drain_state WHEN NEW.drain_token = OLD.drain_token AND OLD.drain_token != '' BEGIN UPDATE worker_drain_state SET drain_token = '' WHERE worker_id = NEW.worker_id; END"
_SCHEMA_STMTS = (
    "CREATE TABLE audit_jobs (dispatch_id TEXT NOT NULL UNIQUE, repo TEXT NOT NULL, pr_number INTEGER NOT NULL CHECK (pr_number >= 1), head_sha TEXT NOT NULL, lane TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('queued','leased','completed','superseded','failed')), lease_token TEXT, worker_id TEXT, leased_at REAL, lease_expires_at REAL, attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0), infra_retries INTEGER NOT NULL DEFAULT 0 CHECK (infra_retries >= 0), verdict TEXT, digest TEXT, summary TEXT, findings_count INTEGER, error_code TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (repo, pr_number, head_sha, lane))",
    "CREATE INDEX idx_audit_jobs_queue ON audit_jobs (status, lane, created_at)",
    "CREATE INDEX idx_audit_jobs_pr_lane ON audit_jobs (repo, pr_number, lane, status)",
    "CREATE UNIQUE INDEX idx_audit_jobs_lease_token ON audit_jobs (lease_token) WHERE lease_token IS NOT NULL",
    "CREATE TABLE worker_heartbeats (worker_id TEXT PRIMARY KEY, version TEXT NOT NULL, lanes_json TEXT NOT NULL, host TEXT NOT NULL, last_seen_at REAL NOT NULL, active_jobs INTEGER NOT NULL DEFAULT 0 CHECK (active_jobs >= 0), status TEXT NOT NULL DEFAULT 'online')",
    "CREATE TABLE repo_policies (repo TEXT PRIMARY KEY, policy_json TEXT NOT NULL, updated_at REAL NOT NULL, updated_by TEXT NOT NULL)",
    "CREATE TABLE superseded_leases (token_hash TEXT PRIMARY KEY, worker_id TEXT NOT NULL, superseded_at REAL NOT NULL)",
    "CREATE INDEX idx_superseded_leases_ts ON superseded_leases (superseded_at)",
    "CREATE TABLE pr_lane_heads (repo TEXT NOT NULL, pr_number INTEGER NOT NULL CHECK (pr_number >= 1), lane TEXT NOT NULL, head_sha TEXT NOT NULL, observed_at REAL NOT NULL, PRIMARY KEY (repo, pr_number, lane))",
)

class GateStateStoreError(RuntimeError): ...
class GateStateStoreCorruptError(GateStateStoreError): ...
class GateStateStoreSecurityError(GateStateStoreError): ...
class GateStateStoreValidationError(GateStateStoreError, ValueError): ...
class WorkerDrainConflictError(GateStateStoreError):
    def __init__(self, message: str, *, detail: Mapping[str, Any] | None = None, draining_workers: Sequence[Mapping[str, Any]] | None = None) -> None:
        super().__init__(message)
        raw_rows = draining_workers if draining_workers is not None else (detail.get("draining_workers") if isinstance(detail, Mapping) and isinstance(detail.get("draining_workers"), Sequence) and not isinstance(detail.get("draining_workers"), (str, bytes)) else ())
        rows = [dict(row) for row in raw_rows if isinstance(row, Mapping)]
        self.draining_workers: list[dict[str, Any]] = rows
        self.detail: dict[str, Any] = {**(dict(detail) if isinstance(detail, Mapping) else {}), "draining_workers": [dict(row) for row in rows]}

def _req(cond: object, msg: str) -> None:
    if not cond:
        raise GateStateStoreValidationError(msg)
def _req_float(name: str, value: Any, *, positive: bool = False) -> float:
    _req(not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(num := float(value)) and (num > 0.0 if positive else num >= 0.0), f"invalid {name}")
    return float(value)
def _req_int(name: str, value: Any, *, minimum: int = 0, maximum: int | None = None) -> int:
    _req(not isinstance(value, bool) and isinstance(value, int) and value >= minimum and (maximum is None or value <= maximum), f"invalid {name}")
    return value
def _req_str(name: str, value: Any, *, max_len: int = 128, allow_empty: bool = False) -> str:
    _req(isinstance(value, str) and len(value) <= max_len and (bool(value) or allow_empty) and (not value or (value == value.strip() and _PRINTABLE_RE.fullmatch(value) is not None)), f"invalid {name}")
    return value
def _req_worker_id(value: Any, *, allow_wildcard: bool = False) -> str:
    _req(isinstance(value, str) and value == value.strip(), "invalid worker_id")
    if allow_wildcard and value == GLOBAL_DRAIN_TARGET:
        return GLOBAL_DRAIN_TARGET
    _req(_WORKER_ID_RE.fullmatch(value) is not None and ".." not in value, "invalid worker_id")
    return value
def _req_drain_token(name: str, value: Any) -> str:
    _req(isinstance(value, str) and _DRAIN_TOKEN_RE.fullmatch(value) is not None, f"invalid {name}")
    return value
def _drain_id_for_token(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()[:16] if token else ""
def _sanitize_cp_text(name: str, value: Any, *, max_len: int, allow_empty: bool) -> str:
    _req(isinstance(value, str), f"invalid {name}")
    cleaned = value.strip()
    _req(len(cleaned) <= max_len and (bool(cleaned) or allow_empty) and _CONTROL_PLANE_CTRL_RE.search(cleaned) is None and "<!--" not in cleaned and "-->" not in cleaned and (not cleaned or not publication.contains_unsafe_finding_text(cleaned)), f"invalid {name}")
    return cleaned
def validate_control_plane_decision(
    repo: Any, pr_number: Any, head_sha: Any, *, actor: Any, resolves: Any = (), waives: Any = (), note: Any = "", decision_key: Any = None,
) -> tuple[str, int, str, str, tuple[str, ...], tuple[str, ...], str, str]:
    slug = _normalize_repo(repo)
    num = _req_int("pr_number", pr_number, minimum=1, maximum=2_147_483_647)
    _req(isinstance(head_sha, str) and _CONTROL_PLANE_SHA_RE.fullmatch(head_sha) is not None, "invalid head_sha")
    clean_actor = _sanitize_cp_text("actor", actor, max_len=MAX_CONTROL_PLANE_ACTOR_CHARS, allow_empty=False)
    raw_res = () if resolves is None else resolves
    _req(isinstance(raw_res, Sequence) and not isinstance(raw_res, (str, bytes)) and len(raw_res) <= 16 and all(isinstance(x, str) and x in CONTROL_PLANE_RESOLVE_TARGETS for x in raw_res), "invalid resolves")
    clean_resolves = tuple(sorted(set(raw_res)))
    raw_waives = () if waives is None else waives
    _req(isinstance(raw_waives, Sequence) and not isinstance(raw_waives, (str, bytes)) and len(raw_waives) <= MAX_CONTROL_PLANE_WAIVES and all(isinstance(x, str) and "\n" not in x and "\r" not in x and cm_decisions.AUDIT_PUBLICATION_STABLE_ID_RE.fullmatch(x) is not None for x in raw_waives), "invalid waives")
    clean_waives = tuple(sorted(set(raw_waives)))
    _req(bool(clean_resolves or clean_waives), "at least one of resolves or waives is required")
    clean_note = _sanitize_cp_text("note", "" if note is None else note, max_len=MAX_CONTROL_PLANE_NOTE_CHARS, allow_empty=True)
    dkey = hashlib.sha256(json.dumps({"resolves": list(clean_resolves), "waives": list(clean_waives)}, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:32] if decision_key is None else decision_key
    _req(isinstance(dkey, str) and _CONTROL_PLANE_KEY_RE.fullmatch(dkey) is not None, "invalid decision_key")
    return slug, num, head_sha, clean_actor, clean_resolves, clean_waives, clean_note, dkey
def _normalize_lanes(lanes: Sequence[str]) -> tuple[str, ...]:
    _req(isinstance(lanes, Iterable) and not isinstance(lanes, (str, bytes)), "lanes must be a sequence")
    raw_list = list(lanes)
    out = [lane for raw in raw_list if isinstance(lane := vendors.canonicalize_lane_alias(raw), str) and _LANE_RE.fullmatch(lane)]
    _req(len(out) == len(raw_list), "invalid lane")
    return tuple(dict.fromkeys(out))
def _normalize_lane_health(lane_health: Mapping[str, Any] | None, lanes: Sequence[str] = ()) -> dict[str, str]:
    if lane_health is None:
        return {lane: "healthy" for lane in lanes}
    _req(isinstance(lane_health, Mapping) and len(lane_health) <= _MAX_LANE_HEALTH_ENTRIES, "invalid lane_health")
    out: dict[str, str] = {}
    for raw_lane, raw_status in lane_health.items():
        _req(isinstance(raw_lane, str) and isinstance(raw_status, str), "invalid lane_health entry")
        lane = vendors.canonicalize_lane_alias(raw_lane)
        status = raw_status.strip().lower()
        _req(isinstance(lane, str) and _LANE_RE.fullmatch(lane) is not None and status in _LANE_HEALTH_STATES, "invalid lane_health entry")
        out[lane] = status
    return out
def _normalize_repo(repo: str) -> str:
    _req(isinstance(repo, str), "repo must be a string")
    try:
        return normalize_repo_slug(repo)
    except GitHubAppAuthError as exc:
        raise GateStateStoreValidationError(str(exc)) from None
def _normalize_allowlist_entry(entry: str) -> str:
    _req(isinstance(entry, str), "repo must be a string")
    try:
        return normalize_repo_allowlist_entry(entry)
    except GitHubAppAuthError as exc:
        raise GateStateStoreValidationError(str(exc)) from None
def _split_allowed_repos(allowed_repos: Sequence[str] | None) -> tuple[tuple[str, ...] | None, tuple[str, ...], tuple[str, ...]]:
    if allowed_repos is None:
        return None, (), ()
    _req(isinstance(allowed_repos, Iterable) and not isinstance(allowed_repos, (str, bytes)), "allowed_repos must be a sequence")
    entries = tuple(dict.fromkeys(_normalize_allowlist_entry(r) for r in allowed_repos))
    return entries, tuple(e for e in entries if not is_owner_wildcard(e)), tuple(e.split("/", 1)[0] for e in entries if is_owner_wildcard(e))
def _repo_filter_sql(exact: Sequence[str], wildcards: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    parts: list[str] = []
    if exact:
        parts.append(f"repo IN ({','.join('?' for _ in exact)})")
    if wildcards:
        parts.append(f"substr(repo, 1, instr(repo, '/') - 1) IN ({','.join('?' for _ in wildcards)})")
    return (f" AND ({' OR '.join(parts)})", (*exact, *wildcards)) if parts else ("", ())
def _hash_token(token: str) -> str: return hashlib.sha256(token.encode("utf-8")).hexdigest()
def _to_plain_json(v: Any) -> Any: return {str(k): _to_plain_json(x) for k, x in v.items()} if isinstance(v, Mapping) else ([_to_plain_json(x) for x in v] if isinstance(v, (list, tuple)) else v)
def _is_darwin_alias(p: Path) -> bool: return sys.platform == "darwin" and len(p.parts) == 2 and p.parts[0] == "/" and p.parts[1] in {"var", "tmp", "etc"} and os.readlink(p) == f"private/{p.parts[1]}"
def _loads_json(raw: Any, label: str) -> Any:
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise GateStateStoreError(f"corrupt {label} JSON: {exc}") from None
def _assert_private_file(st: os.stat_result, path: Path) -> None:
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
        raise GateStateStoreSecurityError(f"unsafe or unowned store file: {path}")
def _harden_file(path: Path) -> None:
    if os.path.lexists(path):
        _assert_private_file(st := os.lstat(path), path)
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.chmod(path, 0o600)
def _harden_sidecars(path: Path) -> None:
    for suffix in _SIDECARS:
        _harden_file(Path(f"{path}{suffix}"))
def _prepare_file_path(raw_path: str | Path) -> Path:
    raw = os.fspath(raw_path)
    _req(isinstance(raw, str) and bool(raw) and "\x00" not in raw and not raw.startswith("file:"), "db_path must be ':memory:' or a local filesystem path")
    path = Path(os.path.abspath(raw))
    if os.path.islink(path) or (os.path.islink(path.parent) and not _is_darwin_alias(path.parent)):
        raise GateStateStoreSecurityError(f"symlink rejected for store path: {path}")
    cur = Path(path.parent.anchor)
    for part in path.parent.parts[1:]:
        cur = cur / part
        if not os.path.lexists(cur):
            try:
                os.mkdir(cur, 0o700)
                os.chmod(cur, 0o700)
            except FileExistsError:
                pass
        st = os.lstat(cur)
        if (stat.S_ISLNK(st.st_mode) and not _is_darwin_alias(cur)) or (not stat.S_ISLNK(st.st_mode) and not stat.S_ISDIR(st.st_mode)):
            raise GateStateStoreSecurityError(f"unsafe ancestor for store path: {cur}")
    _harden_sidecars(path)
    if os.path.lexists(path):
        _harden_file(path)
        return path
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise GateStateStoreSecurityError(f"symlink rejected: {path}") from exc
        if exc.errno == errno.EEXIST:
            _harden_file(path)
            return path
        raise
    try:
        _assert_private_file(os.fstat(fd), path)
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return path

class GateStateStore:
    """Thread-safe SQLite store for audit jobs, worker heartbeats, and repo policies."""
    schema_version: int = SCHEMA_VERSION
    def __init__(self, db_path: str | Path = ":memory:", *, lease_ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS, max_infra_retries: int = DEFAULT_MAX_INFRA_RETRIES, clock: Callable[[], float] = time.time) -> None:
        self._lease_ttl_seconds, self._max_infra_retries = _req_float("lease_ttl_seconds", lease_ttl_seconds, positive=True), _req_int("max_infra_retries", max_infra_retries, minimum=0)
        _req(callable(clock), "clock must be callable")
        self._clock, self._lock = clock, threading.RLock()
        self._job_available, self._is_memory = threading.Condition(self._lock), (raw := os.fspath(db_path)) == ":memory:"
        self._path: Path | None = None if self._is_memory else _prepare_file_path(raw)
        self._conn: sqlite3.Connection | None = sqlite3.connect(":memory:" if self._is_memory else str(self._path), timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self._configure_and_init()
            if self._path is not None:
                _harden_sidecars(self._path)
        except sqlite3.DatabaseError as exc:
            self.close()
            raise GateStateStoreError(f"corrupt or unreadable SQLite store: {exc}") from exc
        except BaseException:
            self.close()
            raise
    @property
    def db_path(self) -> Path | str: return ":memory:" if self._path is None else self._path
    def __enter__(self) -> GateStateStore: return self
    def __exit__(self, *_exc: object) -> None: self.close()
    def _now_ts(self, now: float | None) -> float: return _req_float("now", self._clock() if now is None else now)
    def _ttl(self, ttl: float | None) -> float: return self._lease_ttl_seconds if ttl is None else _req_float("lease_ttl_seconds", ttl, positive=True)
    def _expiry(self, ts: float, ttl: float) -> float:
        _req(math.isfinite(exp := ts + ttl) and exp > ts, "invalid lease expiry")
        return exp
    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self._job_available.notify_all()
    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise GateStateStoreError("gate state store is closed")
        return self._conn
    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn_or_raise()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    @contextmanager
    def _read_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn_or_raise()
        conn.execute("BEGIN DEFERRED")
        try:
            yield conn
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
    def _configure_and_init(self) -> None:
        conn = self._conn_or_raise()
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        if not self._is_memory:
            if (mode := conn.execute("PRAGMA journal_mode = WAL").fetchone()) is None or str(mode[0]).lower() != "wal":
                raise GateStateStoreError("failed to enable SQLite WAL journal mode")
            conn.execute("PRAGMA synchronous = FULL")
        with self._write_tx() as tx:
            version = int(tx.execute("PRAGMA user_version").fetchone()[0])
            existing = {r[0] for r in tx.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()}
            if version == 0 and not existing:
                for stmt in _SCHEMA_STMTS:
                    tx.execute(stmt)
                tx.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif version == SCHEMA_VERSION:
                for table, cols in _REQUIRED_COLUMNS.items():
                    if not cols.issubset({r[1] for r in tx.execute(f"PRAGMA table_info({table})").fetchall()}):
                        raise GateStateStoreError(f"incomplete schema for table {table!r}")
            else:
                raise GateStateStoreError(f"unsupported schema_version: {version}")
            tx.execute(_PUB_TABLE_SQL)
            tx.execute(_P2_FOLLOWUP_TABLE_SQL)
            tx.execute(_DRAIN_TABLE_SQL)
            tx.execute(_STEWARD_COMMENT_TABLE_SQL)
            tx.execute(_STEWARD_UPDATE_TABLE_SQL)
            tx.execute(_CONTROL_PLANE_DECISIONS_TABLE_SQL)
            cp_cols = {r[1] for r in tx.execute("PRAGMA table_info(control_plane_decisions)").fetchall()}
            if not _CONTROL_PLANE_DECISION_COLUMNS.issubset(cp_cols):
                raise GateStateStoreError("incomplete schema for table 'control_plane_decisions'")
            drain_cols = {r[1] for r in tx.execute("PRAGMA table_info(worker_drain_state)").fetchall()}
            if not _DRAIN_COLUMNS.issubset(drain_cols):
                raise GateStateStoreError("incomplete schema for table 'worker_drain_state'")
            if "drain_token" not in drain_cols:
                tx.execute("ALTER TABLE worker_drain_state ADD COLUMN drain_token TEXT NOT NULL DEFAULT ''")
            tx.execute(_DRAIN_TOKEN_TRIGGER_SQL)
            if "comment_id" not in {r[1] for r in tx.execute("PRAGMA table_info(p2_followup_claims)").fetchall()}: tx.execute("ALTER TABLE p2_followup_claims ADD COLUMN comment_id INTEGER")  # noqa: E701
            if "last_finished_at" not in {r[1] for r in tx.execute("PRAGMA table_info(steward_ci_comment_claims)").fetchall()}: tx.execute("ALTER TABLE steward_ci_comment_claims ADD COLUMN last_finished_at REAL NOT NULL DEFAULT 0")  # noqa: E701
            if "lane_health_json" not in {r[1] for r in tx.execute("PRAGMA table_info(worker_heartbeats)").fetchall()}: tx.execute("ALTER TABLE worker_heartbeats ADD COLUMN lane_health_json TEXT NOT NULL DEFAULT '{}'")  # noqa: E701
    @staticmethod
    def _job_dict(row: sqlite3.Row, *, include_lease_token: bool = False) -> dict[str, Any]:
        return dict(row) if include_lease_token else {k: row[k] for k in row.keys() if k != "lease_token"}
    @staticmethod
    def _supersede_others(conn: sqlite3.Connection, key: AuditDispatchKey, ts: float) -> None:
        if stale := conn.execute("SELECT lease_token, worker_id FROM audit_jobs WHERE repo=? AND pr_number=? AND lane=? AND head_sha!=? AND status='leased' AND lease_token IS NOT NULL AND worker_id IS NOT NULL", (key.repo, key.pr_number, key.lane, key.head_sha)).fetchall():
            conn.executemany("INSERT OR REPLACE INTO superseded_leases (token_hash, worker_id, superseded_at) VALUES (?, ?, ?)", [(_hash_token(r["lease_token"]), r["worker_id"], ts) for r in stale])
            conn.executemany("DELETE FROM audit_job_publications WHERE lease_token=?", [(r["lease_token"],) for r in stale])
            conn.execute("DELETE FROM superseded_leases WHERE superseded_at < ?", (ts - _SUPERSEDED_TTL,))
        conn.execute("UPDATE audit_jobs SET status='superseded', lease_token=NULL, updated_at=? WHERE repo=? AND pr_number=? AND lane=? AND head_sha!=? AND status IN ('queued','leased')", (ts, key.repo, key.pr_number, key.lane, key.head_sha))
        conn.execute("INSERT INTO pr_lane_heads (repo, pr_number, lane, head_sha, observed_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(repo, pr_number, lane) DO UPDATE SET head_sha=excluded.head_sha, observed_at=MAX(pr_lane_heads.observed_at, excluded.observed_at)", (key.repo, key.pr_number, key.lane, key.head_sha, ts))
    def enqueue_job(self, key: AuditDispatchKey, *, force_retry: bool = False, now: float | None = None) -> tuple[bool, dict[str, Any]]:
        _req(isinstance(key, AuditDispatchKey) and type(force_retry) is bool, "invalid enqueue_job arguments")
        kargs = (key.repo, key.pr_number, key.head_sha, key.lane)
        with self._lock:
            with self._write_tx() as conn:
                ts = self._now_ts(now)
                existing = conn.execute("SELECT * FROM audit_jobs WHERE repo=? AND pr_number=? AND head_sha=? AND lane=?", kargs).fetchone()
                cur_head = conn.execute("SELECT head_sha, observed_at FROM pr_lane_heads WHERE repo=? AND pr_number=? AND lane=?", (key.repo, key.pr_number, key.lane)).fetchone()
                head_ts = None if cur_head is None else float(cur_head["observed_at"])
                if head_ts is not None and ts < head_ts:
                    if existing is None:
                        conn.execute("INSERT INTO audit_jobs (dispatch_id, repo, pr_number, head_sha, lane, status, attempts, infra_retries, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'superseded', 0, 0, ?, ?)", (key.dispatch_id(), *kargs, ts, ts))
                        existing = conn.execute("SELECT * FROM audit_jobs WHERE repo=? AND pr_number=? AND head_sha=? AND lane=?", kargs).fetchone()
                    return False, self._job_dict(existing)
                if existing is not None:
                    st = existing["status"]
                    if st in ("queued", "leased") or (not force_retry and st in ("completed", "failed")):
                        self._supersede_others(conn, key, ts)
                        conn.execute("UPDATE audit_jobs SET updated_at=MAX(updated_at, ?) WHERE repo=? AND pr_number=? AND head_sha=? AND lane=?", (ts, *kargs))
                        return False, self._job_dict(conn.execute("SELECT * FROM audit_jobs WHERE repo=? AND pr_number=? AND head_sha=? AND lane=?", kargs).fetchone())
                    can_requeue = (
                        (force_retry and ts >= max(float(existing["created_at"]), float(existing["updated_at"])))
                        or (st == "superseded" and (existing["error_code"] == "shadow_mode_blocked" or cur_head is None or (cur_head["head_sha"] != key.head_sha and ts > head_ts and ts > float(existing["updated_at"]))))
                    )
                    if not can_requeue:
                        return False, self._job_dict(existing)
                self._supersede_others(conn, key, ts)
                sql, params = (
                    ("UPDATE audit_jobs SET status='queued', lease_token=NULL, worker_id=NULL, leased_at=NULL, lease_expires_at=NULL, infra_retries=0, verdict=NULL, digest=NULL, summary=NULL, findings_count=NULL, error_code=NULL, created_at=?, updated_at=? WHERE repo=? AND pr_number=? AND head_sha=? AND lane=?", (ts, ts, *kargs))
                    if existing is not None else
                    ("INSERT INTO audit_jobs (dispatch_id, repo, pr_number, head_sha, lane, status, attempts, infra_retries, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'queued', 0, 0, ?, ?)", (key.dispatch_id(), *kargs, ts, ts))
                )
                conn.execute(sql, params)
                row = conn.execute("SELECT * FROM audit_jobs WHERE repo=? AND pr_number=? AND head_sha=? AND lane=?", kargs).fetchone()
            self._job_available.notify_all()
            return True, self._job_dict(row)
    @staticmethod
    def _reap_uncertain_publications(conn: sqlite3.Connection, ts: float) -> None:
        conn.execute("UPDATE audit_jobs SET status='failed', lease_token=NULL, worker_id=NULL, error_code='publication_state_uncertain', updated_at=? WHERE status='leased' AND lease_expires_at<=? AND lease_token IN (SELECT lease_token FROM audit_job_publications)", (ts, ts))
        conn.execute("DELETE FROM audit_job_publications WHERE expires_at<=?", (ts,))
    @staticmethod
    def _is_worker_draining_tx(conn: sqlite3.Connection, worker_id: str) -> bool:
        return conn.execute("SELECT 1 FROM worker_drain_state WHERE worker_id IN (?, ?) LIMIT 1", (GLOBAL_DRAIN_TARGET, worker_id)).fetchone() is not None
    @staticmethod
    def _count_in_flight_jobs_tx(conn: sqlite3.Connection, worker_id: str | None, ts: float) -> int:
        if worker_id is None or worker_id == GLOBAL_DRAIN_TARGET:
            row = conn.execute("SELECT COUNT(*) FROM audit_jobs WHERE status='leased' AND lease_expires_at IS NOT NULL AND lease_expires_at>?", (ts,)).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) FROM audit_jobs WHERE status='leased' AND worker_id=? AND lease_expires_at IS NOT NULL AND lease_expires_at>?", (worker_id, ts)).fetchone()
        return int(row[0]) if row is not None else 0
    @staticmethod
    def _decode_drain_row(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
        try:
            wid = _req_worker_id(row["worker_id"], allow_wildcard=True)
            reason = _req_str("reason", row["reason"], max_len=256, allow_empty=True)
            requested_by = _req_str("requested_by", row["requested_by"], max_len=128, allow_empty=True)
            requested_at = _req_float("requested_at", row["requested_at"])
        except (GateStateStoreValidationError, KeyError, TypeError, ValueError) as exc:
            raise GateStateStoreCorruptError(f"corrupt persisted worker drain row: {exc}") from None
        if publication.contains_unsafe_finding_text(reason) or publication.contains_unsafe_finding_text(requested_by):
            raise GateStateStoreCorruptError("corrupt persisted worker drain row: unsafe metadata")
        keys = row.keys()
        if "drain_token" in keys:
            raw_tok = row["drain_token"]
            if not isinstance(raw_tok, str) or (raw_tok and _DRAIN_TOKEN_RE.fullmatch(raw_tok) is None):
                raise GateStateStoreCorruptError("corrupt persisted worker drain row: invalid drain_token")
            drain_id = _drain_id_for_token(raw_tok)
        elif "drain_id" in keys:
            raw_id = row["drain_id"]
            if not isinstance(raw_id, str) or (raw_id and _DRAIN_ID_RE.fullmatch(raw_id) is None):
                raise GateStateStoreCorruptError("corrupt persisted worker drain row: invalid drain_id")
            drain_id = raw_id
        else:
            drain_id = ""
        return {"worker_id": wid, "reason": reason, "requested_at": requested_at, "requested_by": requested_by, "drain_id": drain_id}
    @classmethod
    def _list_draining_workers_tx(cls, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute("SELECT worker_id, reason, requested_at, requested_by, drain_token FROM worker_drain_state ORDER BY worker_id ASC").fetchall()
        return [cls._decode_drain_row(r) for r in rows]
    def set_worker_drain(
        self,
        worker_id: str,
        *,
        draining: bool,
        reason: str = "",
        requested_by: str = "",
        if_not_draining: bool = False,
        expected_reason: str | None = None,
        expected_requested_by: str | None = None,
        expected_drain_token: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        wid = _req_worker_id(worker_id, allow_wildcard=True)
        _req(type(draining) is bool, "draining must be a boolean")
        _req(type(if_not_draining) is bool, "if_not_draining must be a boolean")
        _req(not (if_not_draining and not draining), "if_not_draining requires draining=True")
        _req(not (draining and (expected_reason is not None or expected_requested_by is not None or expected_drain_token is not None)), "expected_* checks require draining=False")
        clean_reason = _req_str("reason", reason, max_len=256, allow_empty=True)
        clean_by = _req_str("requested_by", requested_by, max_len=128, allow_empty=True)
        _req(not publication.contains_unsafe_finding_text(clean_reason), "invalid reason")
        _req(not publication.contains_unsafe_finding_text(clean_by), "invalid requested_by")
        clean_exp_reason = None if expected_reason is None else _req_str("expected_reason", expected_reason, max_len=256, allow_empty=True)
        clean_exp_by = None if expected_requested_by is None else _req_str("expected_requested_by", expected_requested_by, max_len=128, allow_empty=True)
        clean_exp_token = None if expected_drain_token is None else _req_drain_token("expected_drain_token", expected_drain_token)
        _req(clean_exp_reason is None or not publication.contains_unsafe_finding_text(clean_exp_reason), "invalid expected_reason")
        _req(clean_exp_by is None or not publication.contains_unsafe_finding_text(clean_exp_by), "invalid expected_requested_by")
        with self._lock:
            with self._write_tx() as conn:
                ts = self._now_ts(now)
                drain_token = ""
                if draining:
                    if if_not_draining:
                        conflicts = (
                            self._list_draining_workers_tx(conn)
                            if wid == GLOBAL_DRAIN_TARGET
                            else [self._decode_drain_row(r) for r in conn.execute("SELECT worker_id, reason, requested_at, requested_by, drain_token FROM worker_drain_state WHERE worker_id IN (?, ?) ORDER BY worker_id ASC", (GLOBAL_DRAIN_TARGET, wid)).fetchall()]
                        )
                        if conflicts:
                            raise WorkerDrainConflictError("worker drain already active", draining_workers=conflicts)
                    drain_token = secrets.token_hex(16)
                    conn.execute("INSERT INTO worker_drain_state (worker_id, reason, requested_at, requested_by, drain_token) VALUES (?, ?, ?, ?, ?) ON CONFLICT(worker_id) DO UPDATE SET reason=excluded.reason, requested_at=excluded.requested_at, requested_by=excluded.requested_by, drain_token=excluded.drain_token", (wid, clean_reason, ts, clean_by, drain_token))
                else:
                    if clean_exp_reason is not None or clean_exp_by is not None or clean_exp_token is not None:
                        row = conn.execute("SELECT worker_id, reason, requested_at, requested_by, drain_token FROM worker_drain_state WHERE worker_id=?", (wid,)).fetchone()
                        if row is None:
                            raise WorkerDrainConflictError("worker drain not active for target", draining_workers=())
                        current = self._decode_drain_row(row)
                        persisted_tok = row["drain_token"]
                        token_mismatch = clean_exp_token is not None and (not persisted_tok or not hmac.compare_digest(persisted_tok, clean_exp_token))
                        if token_mismatch or (clean_exp_reason is not None and current["reason"] != clean_exp_reason) or (clean_exp_by is not None and current["requested_by"] != clean_exp_by):
                            raise WorkerDrainConflictError("worker drain ownership mismatch", draining_workers=(current,))
                    conn.execute("DELETE FROM worker_drain_state WHERE worker_id=?", (wid,))
                effective_draining = self._is_worker_draining_tx(conn, wid)
                in_flight = self._count_in_flight_jobs_tx(conn, None if wid == GLOBAL_DRAIN_TARGET else wid, ts)
            self._job_available.notify_all()
            out: dict[str, Any] = {"worker_id": wid, "draining": effective_draining, "reason": clean_reason if draining else "", "requested_at": ts if draining else None, "requested_by": clean_by if draining else "", "in_flight_jobs": in_flight, "drained": effective_draining and in_flight == 0}
            if draining:
                out["drain_token"], out["drain_id"] = drain_token, _drain_id_for_token(drain_token)
            return out
    def is_worker_draining(self, worker_id: str) -> bool:
        wid = _req_worker_id(worker_id, allow_wildcard=True)
        with self._lock:
            return self._is_worker_draining_tx(self._conn_or_raise(), wid)
    def list_draining_workers(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._list_draining_workers_tx(self._conn_or_raise())
    def count_in_flight_jobs(self, worker_id: str | None = None, *, now: float | None = None) -> int:
        wid = None if worker_id is None else _req_worker_id(worker_id, allow_wildcard=True)
        with self._lock:
            return self._count_in_flight_jobs_tx(self._conn_or_raise(), wid, self._now_ts(now))
    def _claim_job_atomic(self, worker_id: str, lanes: Sequence[str], *, lease_ttl_seconds: float | None = None, allowed_repos: Sequence[str] | None = None, now: float | None = None) -> tuple[dict[str, Any] | None, bool, int]:
        wid, norm_lanes, ttl, claimed_row = _req_worker_id(worker_id), _normalize_lanes(lanes), self._ttl(lease_ttl_seconds), None
        norm_repos, exact_repos, wildcard_owners = _split_allowed_repos(allowed_repos)
        draining, in_flight = False, 0
        with self._lock:
            with self._write_tx() as conn:
                ts = self._now_ts(now)
                expires_at = self._expiry(ts, ttl)
                self._reap_uncertain_publications(conn, ts)
                conn.execute("UPDATE audit_jobs SET status='failed', lease_token=NULL, error_code='lease_expired', updated_at=? WHERE status='leased' AND lease_expires_at<=? AND infra_retries>=?", (ts, ts, self._max_infra_retries))
                reclaimed = conn.execute("UPDATE audit_jobs SET status='queued', lease_token=NULL, worker_id=NULL, leased_at=NULL, lease_expires_at=NULL, infra_retries=infra_retries+1, error_code='lease_expired', updated_at=? WHERE status='leased' AND lease_expires_at<=?", (ts, ts)).rowcount
                draining = self._is_worker_draining_tx(conn, wid)
                if draining:
                    in_flight = self._count_in_flight_jobs_tx(conn, wid, ts)
                else:
                    repo_clause, repo_params = _repo_filter_sql(exact_repos, wildcard_owners)
                    if norm_lanes and (norm_repos is None or norm_repos) and (cand := conn.execute(f"SELECT dispatch_id FROM audit_jobs WHERE status='queued' AND lane IN ({','.join('?' for _ in norm_lanes)}){repo_clause} ORDER BY created_at ASC, dispatch_id ASC LIMIT 1", (*norm_lanes, *repo_params)).fetchone()) is not None:
                        conn.execute("UPDATE audit_jobs SET status='leased', lease_token=?, worker_id=?, leased_at=?, lease_expires_at=?, attempts=attempts+1, updated_at=? WHERE dispatch_id=? AND status='queued'", (secrets.token_urlsafe(32), wid, ts, expires_at, ts, cand["dispatch_id"]))
                        claimed_row = conn.execute("SELECT * FROM audit_jobs WHERE dispatch_id=?", (cand["dispatch_id"],)).fetchone()
            if reclaimed > 0:
                self._job_available.notify_all()
            if draining:
                return None, True, in_flight
            return (None if claimed_row is None else self._job_dict(claimed_row, include_lease_token=True)), False, 0
    def claim_job(self, worker_id: str, lanes: Sequence[str], *, lease_ttl_seconds: float | None = None, allowed_repos: Sequence[str] | None = None, now: float | None = None) -> dict[str, Any] | None:
        return self._claim_job_atomic(worker_id, lanes, lease_ttl_seconds=lease_ttl_seconds, allowed_repos=allowed_repos, now=now)[0]
    def wait_for_job_with_status(self, worker_id: str, lanes: Sequence[str], *, timeout_seconds: float = 0.0, lease_ttl_seconds: float | None = None, allowed_repos: Sequence[str] | None = None) -> tuple[dict[str, Any] | None, bool, int]:
        wid, norm_lanes, ttl, timeout = _req_worker_id(worker_id), _normalize_lanes(lanes), self._ttl(lease_ttl_seconds), min(_req_float("timeout_seconds", timeout_seconds), MAX_WAIT_SECONDS)
        norm_repos, _exact, _wildcards = _split_allowed_repos(allowed_repos)
        deadline, ph = time.monotonic() + timeout, ",".join("?" for _ in norm_lanes)
        with self._job_available:
            self._conn_or_raise()
            while self._conn is not None:
                job, draining, in_flight = self._claim_job_atomic(wid, norm_lanes, lease_ttl_seconds=ttl, allowed_repos=norm_repos)
                if job is not None or timeout <= 0.0 or (not draining and (not norm_lanes or (norm_repos is not None and not norm_repos))):
                    return job, draining, in_flight
                if (remaining := deadline - time.monotonic()) <= 0.0:
                    return None, draining, in_flight
                wait_slice = remaining if self._is_memory else min(remaining, _CROSS_CONN_POLL_SECONDS)
                if not draining:
                    row = self._conn.execute(f"SELECT MIN(lease_expires_at) FROM audit_jobs WHERE status='leased' AND lane IN ({ph})", norm_lanes).fetchone()
                    if row is not None and row[0] is not None:
                        if (until_expiry := float(row[0]) - self._now_ts(None)) <= 0.0:
                            continue
                        wait_slice = min(wait_slice, max(0.001, until_expiry))
                self._job_available.wait(timeout=wait_slice)
        return None, False, 0
    def wait_for_job(self, worker_id: str, lanes: Sequence[str], *, timeout_seconds: float = 0.0, lease_ttl_seconds: float | None = None, allowed_repos: Sequence[str] | None = None) -> dict[str, Any] | None:
        return self.wait_for_job_with_status(worker_id, lanes, timeout_seconds=timeout_seconds, lease_ttl_seconds=lease_ttl_seconds, allowed_repos=allowed_repos)[0]
    def _lookup_lease(self, conn: sqlite3.Connection, lease_token: str, worker_id: str, ts: float) -> tuple[sqlite3.Row | None, str]:
        if (row := conn.execute("SELECT * FROM audit_jobs WHERE lease_token=?", (lease_token,)).fetchone()) is None:
            srow = conn.execute("SELECT token_hash, worker_id FROM superseded_leases WHERE token_hash=?", (th := _hash_token(lease_token),)).fetchone()
            return (None, "superseded") if (srow is not None and hmac.compare_digest(srow["token_hash"], th) and hmac.compare_digest(srow["worker_id"], worker_id)) else (None, "lease_invalid_or_expired")
        if not (row["lease_token"] and row["worker_id"] and hmac.compare_digest(row["lease_token"], lease_token) and hmac.compare_digest(row["worker_id"], worker_id)):
            return None, "lease_invalid_or_expired"
        return (row, "active") if (row["status"] == "leased" and row["lease_expires_at"] is not None and float(row["lease_expires_at"]) > ts) else (None, "lease_invalid_or_expired")
    def heartbeat_job(self, lease_token: str, worker_id: str, *, lease_ttl_seconds: float | None = None, now: float | None = None) -> dict[str, Any]:
        _req(isinstance(lease_token, str), "lease_token must be a string")
        wid, ttl = _req_str("worker_id", worker_id), self._ttl(lease_ttl_seconds)
        if not lease_token:
            return {"ok": False, "cancelled": True, "reason": "lease_invalid_or_expired"}
        shortened = False
        with self._lock:
            with self._write_tx() as conn:
                ts = self._now_ts(now)
                new_expiry = self._expiry(ts, ttl)
                row, state = self._lookup_lease(conn, lease_token, wid, ts)
                if state == "superseded" or row is None:
                    return {"ok": state == "superseded", "cancelled": True, "reason": state}
                shortened = new_expiry < float(row["lease_expires_at"])
                conn.execute("UPDATE audit_jobs SET lease_expires_at=?, updated_at=? WHERE dispatch_id=? AND status='leased'", (new_expiry, ts, row["dispatch_id"]))
                conn.execute("UPDATE audit_job_publications SET expires_at=? WHERE lease_token=? AND worker_id=?", (new_expiry, lease_token, wid))
            if shortened:
                self._job_available.notify_all()
            return {"ok": True, "cancelled": False, "reason": "active", "lease_expires_at": new_expiry}
    def reserve_lease_for_completion(self, lease_token: str, worker_id: str, *, expected_key: AuditDispatchKey | None = None, now: float | None = None) -> dict[str, Any]:
        _req(isinstance(lease_token, str) and (expected_key is None or isinstance(expected_key, AuditDispatchKey)), "invalid reserve arguments")
        wid = _req_str("worker_id", worker_id)
        if not lease_token: return {"ok": False, "status": "rejected", "reason": "lease_invalid_or_expired"}  # noqa: E701
        with self._lock, self._write_tx() as conn:
            ts = self._now_ts(now)
            self._reap_uncertain_publications(conn, ts)
            row, state = self._lookup_lease(conn, lease_token, wid, ts)
            if state != "active" or row is None: return {"ok": False, "status": "superseded" if state == "superseded" else "rejected", "reason": state}  # noqa: E701
            if expected_key is not None: _req((row["repo"], int(row["pr_number"]), row["head_sha"], row["lane"]) == (expected_key.repo, expected_key.pr_number, expected_key.head_sha, expected_key.lane), "verdict key mismatch")  # noqa: E701
            new_expiry = self._expiry(ts, self._lease_ttl_seconds)
            try: conn.execute("INSERT INTO audit_job_publications (lease_token, worker_id, reserved_at, expires_at) VALUES (?, ?, ?, ?)", (lease_token, wid, ts, new_expiry))  # noqa: E701
            except sqlite3.IntegrityError: return {"ok": False, "status": "rejected", "reason": "lease_in_progress"}  # noqa: E701
            conn.execute("UPDATE audit_jobs SET lease_expires_at=?, updated_at=? WHERE dispatch_id=? AND status='leased'", (new_expiry, ts, row["dispatch_id"]))
            return {"ok": True, "status": "publishing", "lease_expires_at": new_expiry}
    def release_publication_reservation(self, lease_token: str, worker_id: str, *, abort_error_code: str | None = None, now: float | None = None) -> bool:
        _req(isinstance(lease_token, str) and (abort_error_code is None or (isinstance(abort_error_code, str) and _ERROR_CODE_RE.fullmatch(abort_error_code) is not None)), "invalid release arguments")
        wid = _req_str("worker_id", worker_id)
        with self._lock, self._write_tx() as conn:
            deleted = conn.execute("DELETE FROM audit_job_publications WHERE lease_token=? AND worker_id=?", (lease_token, wid)).rowcount > 0
            if abort_error_code is None: return deleted  # noqa: E701
            return conn.execute("UPDATE audit_jobs SET status='superseded', lease_token=NULL, error_code=?, updated_at=? WHERE lease_token=? AND worker_id=? AND status='leased'", (abort_error_code, self._now_ts(now), lease_token, wid)).rowcount > 0
    def complete_job(self, lease_token: str, worker_id: str, *, verdict: str | None = None, digest: str | None = None, summary: str | None = None, findings_count: int | None = None, infra_error: bool = False, error_code: str | None = None, expected_key: AuditDispatchKey | None = None, from_publishing: bool = False, now: float | None = None) -> dict[str, Any]:
        _req(isinstance(lease_token, str) and type(infra_error) is bool and type(from_publishing) is bool, "invalid complete_job arguments")
        _req(expected_key is None or isinstance(expected_key, AuditDispatchKey), "expected_key must be an AuditDispatchKey")
        wid = _req_str("worker_id", worker_id)
        if error_code is not None:
            _req(isinstance(error_code, str) and _ERROR_CODE_RE.fullmatch(error_code) is not None and not publication.contains_unsafe_finding_text(error_code), "invalid error_code")
        if infra_error:
            _req(verdict is None and digest is None and summary is None and findings_count in (None, 0), "verdict metadata not allowed on infra_error")
        else:
            _req(error_code is None, "error_code not allowed on non-error completion")
            _req(isinstance(verdict, str) and isinstance(digest, str) and isinstance(summary, str), "verdict, digest, and summary are required")
        if not lease_token:
            return {"ok": False, "status": "rejected", "reason": "lease_invalid_or_expired"}
        requeued = False
        with self._lock:
            with self._write_tx() as conn:
                ts = self._now_ts(now)
                self._reap_uncertain_publications(conn, ts)
                has_pub = conn.execute("SELECT 1 FROM audit_job_publications WHERE lease_token=? AND worker_id=?", (lease_token, wid)).fetchone() is not None
                if from_publishing and not has_pub: return {"ok": False, "status": "rejected", "reason": "lease_invalid_or_expired"}  # noqa: E701
                if not from_publishing and has_pub: return {"ok": False, "status": "rejected", "reason": "lease_in_progress"}  # noqa: E701
                row, state = self._lookup_lease(conn, lease_token, wid, ts)
                if state == "superseded" or row is None:
                    return {"ok": False, "status": "superseded" if state == "superseded" else "rejected", "reason": state}
                if expected_key is not None:
                    _req((row["repo"], int(row["pr_number"]), row["head_sha"], row["lane"]) == (expected_key.repo, expected_key.pr_number, expected_key.head_sha, expected_key.lane), "verdict key mismatch")
                did = row["dispatch_id"]
                if infra_error:
                    retries, code = int(row["infra_retries"]), error_code or "infra_error"
                    if retries < self._max_infra_retries:
                        conn.execute("UPDATE audit_jobs SET status='queued', lease_token=NULL, worker_id=NULL, leased_at=NULL, lease_expires_at=NULL, infra_retries=?, error_code=?, updated_at=? WHERE dispatch_id=? AND status='leased'", (retries + 1, code, ts, did))
                        requeued, result = True, {"ok": True, "status": "requeued", "infra_retries": retries + 1}
                    else:
                        conn.execute("UPDATE audit_jobs SET status='failed', lease_token=NULL, error_code=?, updated_at=? WHERE dispatch_id=? AND status='leased'", (code, ts, did))
                        result = {"ok": True, "status": "failed", "infra_retries": retries, "error_code": code}
                else:
                    try:
                        payload = AuditVerdictPayload(row["repo"], int(row["pr_number"]), row["head_sha"], row["lane"], verdict=verdict, digest=digest, summary=summary, findings_count=findings_count)
                    except (AuditDispatchError, TypeError, ValueError) as exc:
                        raise GateStateStoreValidationError(str(exc)) from None
                    conn.execute("UPDATE audit_jobs SET status='completed', lease_token=NULL, verdict=?, digest=?, summary=?, findings_count=?, error_code=NULL, updated_at=? WHERE dispatch_id=? AND status='leased'", (payload.verdict, payload.digest, payload.summary, payload.findings_count, ts, did))
                    result = {"ok": True, "status": "completed"}
                if from_publishing: conn.execute("DELETE FROM audit_job_publications WHERE lease_token=?", (lease_token,))  # noqa: E701
                result["job"] = self._job_dict(conn.execute("SELECT * FROM audit_jobs WHERE dispatch_id=?", (did,)).fetchone())
            if requeued:
                self._job_available.notify_all()
            return result
    def has_dispatched(self, key: AuditDispatchKey) -> bool:
        _req(isinstance(key, AuditDispatchKey), "key must be an AuditDispatchKey")
        with self._lock:
            return self._conn_or_raise().execute("SELECT 1 FROM audit_jobs WHERE repo=? AND pr_number=? AND head_sha=? AND lane=? AND status IN ('queued','leased','completed')", (key.repo, key.pr_number, key.head_sha, key.lane)).fetchone() is not None
    def touch_worker_heartbeat(self, worker_id: str, *, active_jobs: int | None = None, lane_health: Mapping[str, Any] | None = None, now: float | None = None) -> bool:
        wid, active = _req_worker_id(worker_id), (None if active_jobs is None else _req_int("active_jobs", active_jobs, minimum=0))
        norm_health = None if lane_health is None else _normalize_lane_health(lane_health)
        with self._lock, self._write_tx() as conn:
            ts = self._now_ts(now)
            sets, params = ["last_seen_at=?", "status='online'"], [ts]
            if active is not None:
                sets.append("active_jobs=?"); params.append(active)  # noqa: E702
            if norm_health is not None:
                sets.append("lane_health_json=?"); params.append(json.dumps(norm_health, sort_keys=True, separators=(",", ":")))  # noqa: E702
            params.append(wid)
            return conn.execute(f"UPDATE worker_heartbeats SET {', '.join(sets)} WHERE worker_id=?", params).rowcount > 0
    def record_worker_heartbeat(self, worker_id: str, *, version: str, lanes: Sequence[str], host: str = "", active_jobs: int = 0, lane_health: Mapping[str, Any] | None = None, now: float | None = None) -> dict[str, Any]:
        wid, ver, norm_lanes = _req_worker_id(worker_id), _req_str("version", version, max_len=64), _normalize_lanes(lanes)
        host_val, active, norm_health = _req_str("host", host, max_len=253, allow_empty=True), _req_int("active_jobs", active_jobs, minimum=0), _normalize_lane_health(lane_health, norm_lanes)
        with self._lock, self._write_tx() as conn:
            ts = self._now_ts(now)
            conn.execute("INSERT INTO worker_heartbeats (worker_id, version, lanes_json, host, last_seen_at, active_jobs, status, lane_health_json) VALUES (?, ?, ?, ?, ?, ?, 'online', ?) ON CONFLICT(worker_id) DO UPDATE SET version=excluded.version, lanes_json=excluded.lanes_json, host=excluded.host, last_seen_at=excluded.last_seen_at, active_jobs=excluded.active_jobs, status='online', lane_health_json=excluded.lane_health_json", (wid, ver, json.dumps(list(norm_lanes), separators=(",", ":")), host_val, ts, active, json.dumps(norm_health, sort_keys=True, separators=(",", ":"))))
        return {"worker_id": wid, "version": ver, "lanes": list(norm_lanes), "lane_health": norm_health, "host": host_val, "last_seen_at": ts, "active_jobs": active, "status": "online"}
    def _list_workers_tx(self, conn: sqlite3.Connection, *, stale_after: float, ts: float, draining_ids: frozenset[str], in_flight_by_worker: Mapping[str, int]) -> list[dict[str, Any]]:
        global_draining = GLOBAL_DRAIN_TARGET in draining_ids
        rows = conn.execute("SELECT worker_id, version, lanes_json, host, last_seen_at, active_jobs, lane_health_json FROM worker_heartbeats ORDER BY worker_id ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            wid, seen = r["worker_id"], float(r["last_seen_at"])
            lanes_list = _loads_json(r["lanes_json"], "worker lanes")
            parsed_health = _loads_json(r["lane_health_json"] or "{}", "worker lane_health")
            lane_health = parsed_health if (isinstance(parsed_health, dict) and parsed_health) else {lane: "healthy" for lane in lanes_list if isinstance(lane, str)}
            is_stale, w_draining, w_in_flight = (ts - seen) >= stale_after, global_draining or wid in draining_ids, in_flight_by_worker.get(wid, 0)
            out.append({"worker_id": wid, "version": r["version"], "lanes": lanes_list, "lane_health": lane_health, "host": r["host"], "last_seen_at": seen, "active_jobs": int(r["active_jobs"]), "in_flight_jobs": w_in_flight, "draining": w_draining, "drained": w_draining and w_in_flight == 0, "status": "stale" if is_stale else "online", "stale": is_stale, "age_seconds": round(max(0.0, ts - seen), 3)})
        return out
    @staticmethod
    def _in_flight_by_worker_tx(conn: sqlite3.Connection, ts: float) -> dict[str, int]:
        rows = conn.execute("SELECT worker_id, COUNT(*) AS cnt FROM audit_jobs WHERE status='leased' AND lease_expires_at IS NOT NULL AND lease_expires_at>? AND worker_id IS NOT NULL GROUP BY worker_id", (ts,)).fetchall()
        return {str(r["worker_id"]): int(r["cnt"]) for r in rows}
    @staticmethod
    def _queue_summary_tx(conn: sqlite3.Connection, ts: float) -> dict[str, Any]:
        counts = {s: 0 for s in _JOB_STATUSES}
        counts.update({r["status"]: int(r["cnt"]) for r in conn.execute("SELECT status, COUNT(*) AS cnt FROM audit_jobs GROUP BY status").fetchall() if r["status"] in counts})
        oldest = conn.execute("SELECT MIN(created_at) FROM audit_jobs WHERE status='queued'").fetchone()
        expired = conn.execute("SELECT COUNT(*) FROM audit_jobs WHERE status='leased' AND lease_expires_at<=?", (ts,)).fetchone()
        return {"schema_version": SCHEMA_VERSION, "counts": counts, "total": sum(counts.values()), "expired_leases": int(expired[0]) if expired is not None else 0, "oldest_queued_age_seconds": None if oldest is None or oldest[0] is None else round(max(0.0, ts - float(oldest[0])), 3)}
    def list_workers(self, *, stale_after_seconds: float = DEFAULT_WORKER_STALE_SECONDS, now: float | None = None) -> list[dict[str, Any]]:
        stale_after = _req_float("stale_after_seconds", stale_after_seconds, positive=True)
        with self._lock, self._read_tx() as conn:
            ts = self._now_ts(now)
            draining_ids = frozenset(d["worker_id"] for d in self._list_draining_workers_tx(conn))
            return self._list_workers_tx(conn, stale_after=stale_after, ts=ts, draining_ids=draining_ids, in_flight_by_worker=self._in_flight_by_worker_tx(conn, ts))
    def worker_status_snapshot(self, *, stale_after_seconds: float = DEFAULT_WORKER_STALE_SECONDS, now: float | None = None) -> dict[str, Any]:
        stale_after = _req_float("stale_after_seconds", stale_after_seconds, positive=True)
        with self._lock, self._read_tx() as conn:
            ts = self._now_ts(now)
            draining_workers = self._list_draining_workers_tx(conn)
            draining_ids = frozenset(d["worker_id"] for d in draining_workers)
            global_draining = GLOBAL_DRAIN_TARGET in draining_ids
            in_flight_by_worker = self._in_flight_by_worker_tx(conn, ts)
            in_flight_total = self._count_in_flight_jobs_tx(conn, None, ts)
            policy_count = len([self._decode_policy(r) for r in conn.execute("SELECT repo, policy_json, updated_at, updated_by FROM repo_policies ORDER BY repo ASC").fetchall()])
            return {"workers": self._list_workers_tx(conn, stale_after=stale_after, ts=ts, draining_ids=draining_ids, in_flight_by_worker=in_flight_by_worker), "queue": self._queue_summary_tx(conn, ts), "policy_count": policy_count, "draining": bool(draining_workers), "global_draining": global_draining, "draining_workers": draining_workers, "in_flight_jobs": in_flight_total, "drained": global_draining and in_flight_total == 0}
    def queue_summary(self, *, now: float | None = None) -> dict[str, Any]:
        with self._lock, self._read_tx() as conn:
            return self._queue_summary_tx(conn, self._now_ts(now))
    def upsert_repo_policy(self, repo: str, policy_projection: Mapping[str, Any], *, updated_by: str = "operator", now: float | None = None, preserve_pinned: bool = False) -> dict[str, Any]:
        slug, actor = _normalize_repo(repo), _req_str("updated_by", updated_by)
        _req(isinstance(policy_projection, Mapping) and parse_repo_policy_projection(policy_projection).policy_error is None, "invalid repo policy projection")
        try:
            encoded = json.dumps(_to_plain_json(policy_projection), allow_nan=False, separators=(",", ":"), sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise GateStateStoreValidationError(f"policy_projection is not JSON-serializable: {exc}") from None
        _req(len(encoded.encode("utf-8")) <= MAX_POLICY_BYTES, f"policy_projection exceeds {MAX_POLICY_BYTES} bytes")
        sql = "INSERT INTO repo_policies (repo, policy_json, updated_at, updated_by) VALUES (?, ?, ?, ?) ON CONFLICT(repo) DO UPDATE SET policy_json=excluded.policy_json, updated_at=excluded.updated_at, updated_by=excluded.updated_by" + (" WHERE repo_policies.updated_by='github_api_auto_read' OR substr(repo_policies.updated_by, 1, 21)='github_api_auto_read:'" if preserve_pinned else "")
        with self._lock, self._write_tx() as conn:
            ts = self._now_ts(now)
            cur = conn.execute(sql, (slug, encoded, ts, actor))
            if preserve_pinned and cur.rowcount == 0 and (row := conn.execute("SELECT repo, policy_json, updated_at, updated_by FROM repo_policies WHERE repo=?", (slug,)).fetchone()) is not None:
                return self._decode_policy(row)
        return {"repo": slug, "policy": json.loads(encoded), "updated_at": ts, "updated_by": actor}
    @staticmethod
    def _decode_policy(row: sqlite3.Row) -> dict[str, Any]:
        try: policy = _loads_json(row["policy_json"], "repo policy")  # noqa: E701
        except GateStateStoreError as exc: raise GateStateStoreCorruptError(str(exc)) from None  # noqa: E701
        if not isinstance(policy, Mapping) or parse_repo_policy_projection(policy).policy_error is not None:
            raise GateStateStoreCorruptError("corrupt persisted repo policy projection")
        return {"repo": row["repo"], "policy": dict(policy), "updated_at": float(row["updated_at"]), "updated_by": row["updated_by"]}
    def get_repo_policy(self, repo: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn_or_raise().execute("SELECT repo, policy_json, updated_at, updated_by FROM repo_policies WHERE repo=?", (_normalize_repo(repo),)).fetchone()
        return None if row is None else self._decode_policy(row)
    def get_repo_policy_actor(self, repo: str) -> str | None:
        with self._lock:
            row = self._conn_or_raise().execute("SELECT updated_by FROM repo_policies WHERE repo=?", (_normalize_repo(repo),)).fetchone()
        return None if row is None else str(row["updated_by"])
    def purge_corrupt_auto_read_policies(self) -> int:
        with self._lock, self._write_tx() as conn:
            bad = []
            for r in conn.execute("SELECT repo, policy_json, updated_at, updated_by FROM repo_policies WHERE updated_by='github_api_auto_read' OR substr(updated_by, 1, 21)='github_api_auto_read:'").fetchall():
                try: self._decode_policy(r)  # noqa: E701
                except GateStateStoreError: bad.append((r["repo"],))  # noqa: E701
            if bad: conn.executemany("DELETE FROM repo_policies WHERE repo=?", bad)  # noqa: E701
            return len(bad)
    def purge_legacy_policy_sync_policies(self, repos: Iterable[str], *, exclude_repos: Iterable[str] = ()) -> int:
        entries = sorted({_normalize_allowlist_entry(r) for r in repos})
        excluded = frozenset(_normalize_repo(r) for r in exclude_repos)
        exact = frozenset(e for e in entries if not is_owner_wildcard(e) and e not in excluded)
        wildcards = frozenset(e.split("/", 1)[0] for e in entries if is_owner_wildcard(e))
        if not exact and not wildcards:
            return 0
        deleted = 0
        with self._lock, self._write_tx() as conn:
            rows = conn.execute("SELECT repo FROM repo_policies WHERE updated_by='policy-sync' OR substr(updated_by, 1, 12)='policy-sync:'").fetchall()
            targets = [
                r["repo"]
                for r in rows
                if r["repo"] not in excluded and (r["repo"] in exact or r["repo"].split("/", 1)[0] in wildcards)
            ]
            for i in range(0, len(targets), 500):
                batch = targets[i : i + 500]
                deleted += conn.execute(
                    f"DELETE FROM repo_policies WHERE repo IN ({','.join('?' for _ in batch)}) AND (updated_by='policy-sync' OR substr(updated_by, 1, 12)='policy-sync:')",
                    batch,
                ).rowcount
        return deleted
    def list_repo_policies(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {r["repo"]: self._decode_policy(r) for r in self._conn_or_raise().execute("SELECT repo, policy_json, updated_at, updated_by FROM repo_policies ORDER BY repo ASC").fetchall()}
    def delete_repo_policy(self, repo: str, *, auto_read_only: bool = False) -> bool:
        sql = "DELETE FROM repo_policies WHERE repo=?" + (" AND (updated_by='github_api_auto_read' OR substr(updated_by, 1, 21)='github_api_auto_read:')" if auto_read_only else "")
        with self._lock, self._write_tx() as conn:
            return conn.execute(sql, (_normalize_repo(repo),)).rowcount > 0
    def claim_p2_followup(self, repo: str, pr_number: int, head_sha: str, findings_digest: str, *, ttl_seconds: float = 120.0, now: float | None = None, clear_comment_id: int | None = None, allow_completed_check: bool = False) -> tuple[str | None, int | None, int | None]:
        slug, sha, ts, ttl = _normalize_repo(repo), _req_str("head_sha", head_sha.lower(), max_len=64), self._now_ts(now), _req_float("ttl_seconds", ttl_seconds, positive=True)
        _req_int("pr_number", pr_number, minimum=1); _req_str("findings_digest", findings_digest, max_len=128); clr = None if clear_comment_id is None else _req_int("clear_comment_id", clear_comment_id, minimum=1)  # noqa: E702
        with self._lock, self._write_tx() as conn:
            row = conn.execute("SELECT issue_number, comment_id, expires_at FROM p2_followup_claims WHERE repo=? AND pr_number=? AND head_sha=? AND findings_digest=?", (slug, pr_number, sha, findings_digest)).fetchone()
            if row is not None and float(row["expires_at"]) > ts and not (allow_completed_check and row["comment_id"] is not None): return None, None, None  # noqa: E701
            if row is not None and row["comment_id"] is not None and (clr is None or int(row["comment_id"]) != clr): return None, None, int(row["comment_id"])  # noqa: E701
            tok, prev_issue = secrets.token_hex(16), (int(row["issue_number"]) if row is not None and row["issue_number"] is not None else None)
            conn.execute("INSERT OR REPLACE INTO p2_followup_claims (repo, pr_number, head_sha, findings_digest, claim_token, issue_number, comment_id, expires_at) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)", (slug, pr_number, sha, findings_digest, tok, prev_issue, ts + ttl))
            return tok, prev_issue, None
    def verify_p2_followup_claim(self, repo: str, pr_number: int, head_sha: str, findings_digest: str, claim_token: str, *, now: float | None = None) -> bool:
        with self._lock:
            return self._conn_or_raise().execute("SELECT 1 FROM p2_followup_claims WHERE repo=? AND pr_number=? AND head_sha=? AND findings_digest=? AND claim_token=? AND comment_id IS NULL AND expires_at > ?", (_normalize_repo(repo), pr_number, head_sha.lower(), findings_digest, claim_token, self._now_ts(now))).fetchone() is not None
    def complete_p2_followup(self, repo: str, pr_number: int, head_sha: str, findings_digest: str, claim_token: str, issue_number: int, *, comment_id: int | None = None, ttl_seconds: float = 120.0, now: float | None = None) -> None:
        cid = None if comment_id is None else _req_int("comment_id", comment_id, minimum=1)
        exp = self._now_ts(now) + _req_float("ttl_seconds", ttl_seconds, positive=True) if cid is not None else None
        with self._lock, self._write_tx() as conn: conn.execute("UPDATE p2_followup_claims SET issue_number=?, comment_id=COALESCE(?, comment_id), expires_at=COALESCE(?, expires_at) WHERE repo=? AND pr_number=? AND head_sha=? AND findings_digest=? AND claim_token=?", (_req_int("issue_number", issue_number, minimum=1), cid, exp, _normalize_repo(repo), pr_number, head_sha.lower(), findings_digest, claim_token))  # noqa: E701
    def release_p2_followup(self, repo: str, pr_number: int, head_sha: str, findings_digest: str, claim_token: str, *, clear_issue_number: int | None = None) -> None:
        k = (_normalize_repo(repo), pr_number, head_sha.lower(), findings_digest, claim_token)
        with self._lock, self._write_tx() as conn:
            if clear_issue_number is not None: conn.execute("DELETE FROM p2_followup_claims WHERE repo=? AND pr_number=? AND head_sha=? AND findings_digest=? AND claim_token=? AND comment_id IS NULL AND issue_number=?", (*k, _req_int("clear_issue_number", clear_issue_number, minimum=1)))  # noqa: E701
            else:
                conn.execute("DELETE FROM p2_followup_claims WHERE repo=? AND pr_number=? AND head_sha=? AND findings_digest=? AND claim_token=? AND issue_number IS NULL AND comment_id IS NULL", k)
                conn.execute("UPDATE p2_followup_claims SET expires_at=0 WHERE repo=? AND pr_number=? AND head_sha=? AND findings_digest=? AND claim_token=? AND issue_number IS NOT NULL AND comment_id IS NULL", k)

    def get_steward_ci_comment_id(self, repo: str, pr_number: int) -> int | None:
        with self._lock:
            row = self._conn_or_raise().execute("SELECT comment_id FROM steward_ci_comment_claims WHERE repo=? AND pr_number=?", (_normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1))).fetchone()
            return int(row["comment_id"]) if row is not None and row["comment_id"] is not None else None

    def try_claim_steward_ci_comment(
        self, repo: str, pr_number: int, *, ttl_seconds: float = 60.0,
        min_snapshot_ts: float | None = None, now: float | None = None,
    ) -> tuple[str | None, int | None, str]:
        slug, num, ts, ttl = _normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1), self._now_ts(now), _req_float("ttl_seconds", ttl_seconds, positive=True)
        snap_ts = ts if min_snapshot_ts is None else _req_float("min_snapshot_ts", min_snapshot_ts)
        with self._lock, self._write_tx() as conn:
            row = conn.execute("SELECT comment_id, expires_at, last_written_at, last_finished_at FROM steward_ci_comment_claims WHERE repo=? AND pr_number=?", (slug, num)).fetchone()
            prev_cid = int(row["comment_id"]) if row is not None and row["comment_id"] is not None else None
            prev_written = float(row["last_written_at"]) if row is not None else 0.0
            prev_finished = float(row["last_finished_at"]) if row is not None else 0.0
            if row is not None and prev_written > snap_ts:
                return None, prev_cid, "stale"
            if row is not None and float(row["expires_at"]) > ts:
                return None, prev_cid, "busy"
            tok = secrets.token_hex(16)
            conn.execute(
                "INSERT OR REPLACE INTO steward_ci_comment_claims (repo, pr_number, claim_token, comment_id, expires_at, last_written_at, claim_snapshot_ts, last_finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (slug, num, tok, prev_cid, ts + ttl, prev_written, snap_ts, prev_finished),
            )
            return tok, prev_cid, "claimed"

    def claim_steward_ci_comment(
        self, repo: str, pr_number: int, *, ttl_seconds: float = 60.0,
        min_snapshot_ts: float | None = None, now: float | None = None,
    ) -> tuple[str | None, int | None]:
        tok, cid, _ = self.try_claim_steward_ci_comment(repo, pr_number, ttl_seconds=ttl_seconds, min_snapshot_ts=min_snapshot_ts, now=now)
        return tok, cid

    def get_steward_ci_comment_state(self, repo: str, pr_number: int, *, now: float | None = None) -> tuple[int | None, bool, float]:
        with self._lock:
            row = self._conn_or_raise().execute("SELECT comment_id, expires_at, last_finished_at FROM steward_ci_comment_claims WHERE repo=? AND pr_number=?", (_normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1))).fetchone()
            if row is None:
                return None, False, 0.0
            cid = int(row["comment_id"]) if row["comment_id"] is not None else None
            return cid, float(row["expires_at"]) > self._now_ts(now), float(row["last_finished_at"])

    def verify_steward_ci_comment_claim(self, repo: str, pr_number: int, claim_token: str, *, now: float | None = None) -> bool:
        tok = _req_str("claim_token", claim_token, max_len=64)
        with self._lock:
            return self._conn_or_raise().execute(
                "SELECT 1 FROM steward_ci_comment_claims WHERE repo=? AND pr_number=? AND claim_token=? AND expires_at > ? AND last_written_at <= claim_snapshot_ts",
                (_normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1), tok, self._now_ts(now)),
            ).fetchone() is not None

    def finish_steward_ci_comment(
        self, repo: str, pr_number: int, claim_token: str, *,
        comment_id: int | None = None, clear_comment_id: bool = False,
        wrote_comment: bool = False, now: float | None = None,
    ) -> None:
        slug, num, tok, ts = _normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1), _req_str("claim_token", claim_token, max_len=64), self._now_ts(now)
        cid = None if (comment_id is None or clear_comment_id) else _req_int("comment_id", comment_id, minimum=1)
        with self._lock, self._write_tx() as conn:
            if clear_comment_id:
                conn.execute(
                    "UPDATE steward_ci_comment_claims SET "
                    "comment_id=CASE WHEN expires_at > ? AND last_written_at <= claim_snapshot_ts THEN NULL ELSE comment_id END, "
                    "claim_token='', expires_at=0 WHERE repo=? AND pr_number=? AND claim_token=?",
                    (ts, slug, num, tok),
                )
            elif wrote_comment:
                conn.execute(
                    "UPDATE steward_ci_comment_claims SET "
                    "comment_id=CASE WHEN expires_at > ? AND last_written_at <= claim_snapshot_ts THEN COALESCE(?, comment_id) ELSE COALESCE(comment_id, ?) END, "
                    "claim_token='', expires_at=0, last_written_at=MAX(last_written_at, claim_snapshot_ts), last_finished_at=MAX(last_finished_at, ?) "
                    "WHERE repo=? AND pr_number=? AND claim_token=?",
                    (ts, cid, cid, ts, slug, num, tok),
                )
            else:
                conn.execute(
                    "UPDATE steward_ci_comment_claims SET "
                    "comment_id=CASE WHEN expires_at > ? AND last_written_at <= claim_snapshot_ts THEN COALESCE(?, comment_id) ELSE comment_id END, "
                    "claim_token='', expires_at=0 WHERE repo=? AND pr_number=? AND claim_token=?",
                    (ts, cid, slug, num, tok),
                )

    def record_steward_ci_observed(self, repo: str, pr_number: int, *, observed_at: float) -> None:
        slug, num, ts = _normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1), _req_float("observed_at", observed_at)
        with self._lock, self._write_tx() as conn:
            conn.execute(
                "INSERT INTO steward_ci_comment_claims (repo, pr_number, claim_token, comment_id, expires_at, last_written_at, claim_snapshot_ts) VALUES (?, ?, '', NULL, 0, ?, 0) "
                "ON CONFLICT(repo, pr_number) DO UPDATE SET last_written_at=MAX(last_written_at, excluded.last_written_at)",
                (slug, num, ts),
            )

    def get_steward_branch_update(self, repo: str, pr_number: int) -> tuple[int, frozenset[str]]:
        with self._lock:
            rows = self._conn_or_raise().execute(
                "SELECT head_sha FROM steward_branch_updates WHERE repo=? AND pr_number=?",
                (_normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1)),
            ).fetchall()
            shas = frozenset(str(r["head_sha"]) for r in rows)
            return len(shas), shas

    def get_steward_branch_update_status(self, repo: str, pr_number: int, *, head_sha: str, now: float | None = None) -> str | None:
        slug, num = _normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1)
        sha = _req_str("head_sha", head_sha, max_len=40).lower()
        _req(len(sha) == 40 and all(c in "0123456789abcdef" for c in sha), "invalid head_sha")
        with self._lock, self._write_tx() as conn:
            ts = self._now_ts(now)
            row = conn.execute(
                "SELECT status, expires_at FROM steward_branch_updates WHERE repo=? AND pr_number=? AND head_sha=?",
                (slug, num, sha),
            ).fetchone()
            if row is None:
                return None
            if str(row["status"]) == "pending" and float(row["expires_at"]) > ts:
                return "pending"
            if str(row["status"]) == "pending":
                conn.execute("UPDATE steward_branch_updates SET status='completed', expires_at=0 WHERE repo=? AND pr_number=? AND head_sha=? AND status='pending' AND expires_at <= ?", (slug, num, sha, ts))
            return "completed"

    def try_reserve_steward_branch_update(self, repo: str, pr_number: int, *, head_sha: str, max_updates: int = 3, pending_ttl_seconds: float = 60.0, now: float | None = None) -> bool:
        slug, num, sha, lim, ttl = _normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1), _req_str("head_sha", head_sha, max_len=40).lower(), _req_int("max_updates", max_updates, minimum=1), _req_float("pending_ttl_seconds", pending_ttl_seconds, positive=True)
        _req(len(sha) == 40 and all(c in "0123456789abcdef" for c in sha), "invalid head_sha")
        with self._lock, self._write_tx() as conn:
            ts = self._now_ts(now)
            conn.execute(
                "UPDATE steward_branch_updates SET status='completed', expires_at=0 "
                "WHERE repo=? AND pr_number=? AND status='pending' AND expires_at <= ?",
                (slug, num, ts),
            )
            shas = {str(r["head_sha"]) for r in conn.execute("SELECT head_sha FROM steward_branch_updates WHERE repo=? AND pr_number=?", (slug, num)).fetchall()}
            if sha in shas or len(shas) >= lim:
                return False
            conn.execute("INSERT INTO steward_branch_updates (repo, pr_number, head_sha, updated_at, status, expires_at) VALUES (?, ?, ?, ?, 'pending', ?)", (slug, num, sha, ts, ts + ttl))
            return True

    def mark_steward_branch_update_pending(self, repo: str, pr_number: int, *, head_sha: str, pending_ttl_seconds: float = 60.0, now: float | None = None) -> bool:
        slug, num, sha, ttl = _normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1), _req_str("head_sha", head_sha, max_len=40).lower(), _req_float("pending_ttl_seconds", pending_ttl_seconds, positive=True)
        _req(len(sha) == 40 and all(c in "0123456789abcdef" for c in sha), "invalid head_sha")
        with self._lock, self._write_tx() as conn:
            ts = self._now_ts(now)
            cur = conn.execute(
                "UPDATE steward_branch_updates SET updated_at=MAX(updated_at, ?), expires_at=MAX(expires_at, ?) WHERE repo=? AND pr_number=? AND head_sha=? AND status='pending' AND expires_at > ?",
                (ts, ts + ttl, slug, num, sha, ts),
            )
            if cur.rowcount == 0:
                conn.execute("UPDATE steward_branch_updates SET status='completed', expires_at=0 WHERE repo=? AND pr_number=? AND head_sha=? AND status='pending' AND expires_at <= ?", (slug, num, sha, ts))
            return cur.rowcount > 0

    def complete_steward_branch_update(self, repo: str, pr_number: int, *, head_sha: str) -> None:
        slug, num, sha = _normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1), _req_str("head_sha", head_sha, max_len=40).lower()
        _req(len(sha) == 40 and all(c in "0123456789abcdef" for c in sha), "invalid head_sha")
        with self._lock, self._write_tx() as conn:
            conn.execute("UPDATE steward_branch_updates SET status='completed', expires_at=0 WHERE repo=? AND pr_number=? AND head_sha=?", (slug, num, sha))

    def release_steward_branch_update(self, repo: str, pr_number: int, *, head_sha: str, now: float | None = None) -> None:
        slug, num, sha = _normalize_repo(repo), _req_int("pr_number", pr_number, minimum=1), _req_str("head_sha", head_sha, max_len=40).lower()
        _req(len(sha) == 40 and all(c in "0123456789abcdef" for c in sha), "invalid head_sha")
        with self._lock, self._write_tx() as conn:
            ts = self._now_ts(now)
            cur = conn.execute("DELETE FROM steward_branch_updates WHERE repo=? AND pr_number=? AND head_sha=? AND status='pending' AND expires_at > ?", (slug, num, sha, ts))
            if cur.rowcount == 0:
                conn.execute("UPDATE steward_branch_updates SET status='completed', expires_at=0 WHERE repo=? AND pr_number=? AND head_sha=? AND status='pending' AND expires_at <= ?", (slug, num, sha, ts))

    @staticmethod
    def _decode_control_plane_decision_row(row: sqlite3.Row) -> dict[str, Any]:
        try:
            slug, num, sha, actor, resolves, waives, note, dkey = validate_control_plane_decision(
                row["repo"], row["pr_number"], row["head_sha"],
                actor=row["actor"],
                resolves=_loads_json(row["resolves_json"], "control_plane_decisions.resolves"),
                waives=_loads_json(row["waives_json"], "control_plane_decisions.waives"),
                note=row["note"], decision_key=row["decision_key"],
            )
            created_at = _req_float("created_at", row["created_at"])
        except (GateStateStoreError, KeyError, TypeError, ValueError) as exc:
            raise GateStateStoreCorruptError(f"corrupt persisted control_plane_decision row: {exc}") from None
        return {"repo": slug, "pr_number": num, "head_sha": sha, "decision_key": dkey, "actor": actor, "resolves": list(resolves), "waives": list(waives), "note": note, "created_at": created_at}

    def upsert_control_plane_decision(
        self, repo: str, pr_number: int, head_sha: str, *, actor: str, resolves: Sequence[str] = (),
        waives: Sequence[str] = (), note: str = "", decision_key: str | None = None, now: float | None = None,
    ) -> dict[str, Any]:
        slug, num, sha, clean_actor, clean_resolves, clean_waives, clean_note, dkey = validate_control_plane_decision(
            repo, pr_number, head_sha, actor=actor, resolves=resolves, waives=waives, note=note, decision_key=decision_key,
        )
        res_json, waive_json = json.dumps(list(clean_resolves), separators=(",", ":")), json.dumps(list(clean_waives), separators=(",", ":"))
        with self._lock, self._write_tx() as conn:
            ts = self._now_ts(now)
            conn.execute(
                "INSERT INTO control_plane_decisions (repo, pr_number, head_sha, decision_key, actor, resolves_json, waives_json, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(repo, pr_number, head_sha, decision_key) DO UPDATE SET "
                "actor=excluded.actor, resolves_json=excluded.resolves_json, waives_json=excluded.waives_json, "
                "note=excluded.note, created_at=MAX(control_plane_decisions.created_at, excluded.created_at)",
                (slug, num, sha, dkey, clean_actor, res_json, waive_json, clean_note, ts),
            )
            row = conn.execute(
                "SELECT repo, pr_number, head_sha, decision_key, actor, resolves_json, waives_json, note, created_at "
                "FROM control_plane_decisions WHERE repo=? AND pr_number=? AND head_sha=? AND decision_key=?",
                (slug, num, sha, dkey),
            ).fetchone()
            assert row is not None
            return self._decode_control_plane_decision_row(row)

    def list_control_plane_decisions(self, repo: str, pr_number: int, head_sha: str) -> list[dict[str, Any]]:
        slug = _normalize_repo(repo)
        num = _req_int("pr_number", pr_number, minimum=1, maximum=2_147_483_647)
        _req(isinstance(head_sha, str) and _CONTROL_PLANE_SHA_RE.fullmatch(head_sha) is not None, "invalid head_sha")
        with self._lock:
            rows = self._conn_or_raise().execute(
                "SELECT repo, pr_number, head_sha, decision_key, actor, resolves_json, waives_json, note, created_at "
                "FROM control_plane_decisions WHERE repo=? AND pr_number=? AND head_sha=? ORDER BY created_at ASC, decision_key ASC",
                (slug, num, head_sha),
            ).fetchall()
            return [self._decode_control_plane_decision_row(r) for r in rows]
