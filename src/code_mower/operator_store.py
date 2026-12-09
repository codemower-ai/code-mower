"""Durable single-tenant Operator SQLite store, singleton lease, and fenced ledger."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
import errno
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Any
import uuid

SCHEMA_VERSION = 1
BUSY_TIMEOUT_MS = 5000
MAX_METADATA_BYTES = 16_384
_REQUIRED_TABLES = frozenset({"schema_meta", "operator_leases", "work_items", "action_intents"})
_SIDECARS = ("-wal", "-shm", "-journal")
_INTENT_TRANSITIONS = {
    "pending": frozenset({"reconciling", "succeeded", "failed"}),
    "reconciling": frozenset({"succeeded", "failed"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
}
FORBIDDEN_METADATA_KEYS = frozenset({
    "access_token", "api_key", "authorization", "body", "cookie", "credential", "credentials",
    "diff", "issue_body", "password", "patch", "private_key", "prompt", "prompts",
    "raw_output", "raw_provider_output", "refresh_token", "secret", "secrets", "transcript", "transcripts",
})
_SECRET_RE = re.compile(
    r"(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{20,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}|\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"
    r"|\bxox[baprs]-[A-Za-z0-9-]{10,}|\bBearer\s+[A-Za-z0-9._~+/=-]{16,})"
)
_SCHEMA_STMTS = (
    "CREATE TABLE schema_meta (id INTEGER PRIMARY KEY CHECK (id=1), schema_version INTEGER NOT NULL CHECK (schema_version>=1), updated_at REAL NOT NULL)",
    "CREATE TABLE operator_leases (lease_key TEXT PRIMARY KEY, owner_id TEXT, fencing_token INTEGER NOT NULL CHECK (fencing_token>=1), acquired_at REAL NOT NULL, expires_at REAL NOT NULL)",
    "CREATE TABLE work_items (work_key TEXT PRIMARY KEY, state TEXT NOT NULL, payload_metadata_json TEXT NOT NULL, fencing_token INTEGER NOT NULL CHECK (fencing_token>=1), updated_at REAL NOT NULL)",
    "CREATE TABLE action_intents (idempotency_key TEXT PRIMARY KEY, work_key TEXT NOT NULL, action_type TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('pending','reconciling','succeeded','failed')), fencing_token INTEGER NOT NULL CHECK (fencing_token>=1), settled_fencing_token INTEGER, outcome_metadata_json TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)",
    "CREATE INDEX idx_action_intents_work_status ON action_intents (work_key, status)",
)


class OperatorStoreError(RuntimeError):
    """Base error for Operator durable store failures."""
class StoreSchemaError(OperatorStoreError):
    """Unsupported, newer, or corrupt store schema or SQLite integrity failure."""
class StoreSecurityError(OperatorStoreError):
    """DB path violates symlink, ownership, or permission invariants."""
class StoreValidationError(OperatorStoreError):
    """Invalid input, metadata bound/privacy violation, or illegal transition."""
class LeaseContentionError(OperatorStoreError):
    """Lease is actively held by a different owner."""
class StaleFencingTokenError(OperatorStoreError):
    """Lease is missing, expired, held by another owner, or fencing token is stale."""


@dataclass(frozen=True)
class LeaseRecord:
    lease_key: str
    owner_id: str
    fencing_token: int
    acquired_at: float
    expires_at: float

@dataclass(frozen=True)
class WorkItemRecord:
    work_key: str
    state: str
    payload_metadata: dict[str, Any]
    fencing_token: int
    updated_at: float

@dataclass(frozen=True)
class ActionIntent:
    idempotency_key: str
    work_key: str
    action_type: str
    status: str
    fencing_token: int
    created_at: float
    updated_at: float
    settled_fencing_token: int | None = None
    outcome_metadata: dict[str, Any] | None = None


def _req_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or any(ord(c) < 32 for c in value):
        raise StoreValidationError(f"{name} must be a printable non-empty string <= 256 chars")
    return value

def _req_num(name: str, value: Any, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise StoreValidationError(f"{name} must be a finite number")
    val = float(value)
    if val <= 0.0 if positive else val < 0.0:
        raise StoreValidationError(f"{name} must be {'> 0' if positive else '>= 0'}")
    return val

def _req_token(token: Any) -> int:
    if isinstance(token, bool) or not isinstance(token, int):
        raise StoreValidationError("fencing_token must be an integer")
    if token < 1:
        raise StaleFencingTokenError(f"invalid fencing_token {token}")
    return token

def _validate_meta(value: Any, depth: int = 0) -> None:
    if depth > 8:
        raise StoreValidationError("metadata nesting exceeds allowed depth")
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise StoreValidationError("metadata floats must be finite")
    elif isinstance(value, str) and _SECRET_RE.search(value):
        raise StoreValidationError("metadata must not contain secret material")
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_meta(item, depth + 1)
    elif isinstance(value, Mapping):
        for k, item in value.items():
            if not isinstance(k, str) or not k or len(k) > 128 or k.lower() in FORBIDDEN_METADATA_KEYS:
                raise StoreValidationError(f"disallowed metadata key: {k!r}")
            _validate_meta(item, depth + 1)
    elif not isinstance(value, (float, str)):
        raise StoreValidationError(f"unsupported metadata value type: {type(value).__name__}")

def _serialize_metadata(payload_metadata: Mapping[str, Any]) -> str:
    if not isinstance(payload_metadata, Mapping):
        raise StoreValidationError("payload_metadata must be a JSON object mapping")
    _validate_meta(payload_metadata)
    encoded = json.dumps(payload_metadata, allow_nan=False, separators=(",", ":"), sort_keys=True)
    if len(encoded.encode("utf-8")) > MAX_METADATA_BYTES:
        raise StoreValidationError(f"payload_metadata exceeds {MAX_METADATA_BYTES} byte limit")
    return encoded

def _assert_private(st: os.stat_result, path: Path, *, directory: bool = False) -> None:
    ok = stat.S_ISDIR(st.st_mode) if directory else (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
    if stat.S_ISLNK(st.st_mode) or not ok or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
        raise StoreSecurityError(f"unsafe or unowned store path (symlinks/links rejected): {path}")

def _ensure_secure_parent(parent: Path) -> None:
    missing: list[Path] = []
    cur = parent
    while not os.path.lexists(cur):
        missing.append(cur)
        if cur.parent == cur:
            raise StoreSecurityError(f"cannot create parent directory: {parent}")
        cur = cur.parent
    st = os.lstat(cur)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise StoreSecurityError(f"store parent must be a real directory, not symlink: {cur}")
    for d in reversed(missing):
        os.mkdir(d, 0o700)
        os.chmod(d, 0o700)
    _assert_private(os.lstat(parent), parent, directory=True)
    os.chmod(parent, 0o700)

def _open_nofollow(path: Path, flags: int) -> int:
    try:
        fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise StoreSecurityError(f"refusing symlinked store path: {path}") from exc
        raise
    try:
        _assert_private(os.fstat(fd), path)
        os.fchmod(fd, 0o600)
        return fd
    except Exception:
        os.close(fd)
        raise

def _fs_path(path: Path, label: str) -> str:
    raw = str(path)
    if not raw or raw == ":memory:" or raw.startswith("file:"):
        raise StoreValidationError(f"{label} must be a local filesystem path")
    return raw


class OperatorStore:
    """Durable single-tenant SQLite store with singleton leases and fenced CAS writes."""

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        raw = _fs_path(self._path, "db_path")
        _ensure_secure_parent(self._path.parent)
        for cand in (self._path, *(Path(f"{self._path}{s}") for s in _SIDECARS)):
            if os.path.lexists(cand):
                _assert_private(os.lstat(cand), cand)
        os.close(_open_nofollow(self._path, os.O_RDWR | os.O_CREAT))
        self._conn: sqlite3.Connection | None = sqlite3.connect(raw, timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        try:
            self._configure_and_init()
            for s in _SIDECARS:
                if os.path.lexists(f"{self._path}{s}"):
                    os.close(_open_nofollow(Path(f"{self._path}{s}"), os.O_RDONLY))
        except sqlite3.DatabaseError as exc:
            self.close()
            raise StoreSchemaError(f"corrupt or unreadable SQLite store: {exc}") from exc
        except Exception:
            self.close()
            raise

    @property
    def path(self) -> Path: return self._path
    def __enter__(self) -> OperatorStore: return self
    def __exit__(self, *_exc: object) -> None: self.close()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise OperatorStoreError("operator store is closed")
        return self._conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn_or_raise()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    @contextmanager
    def _fenced_tx(self, lease_key: str, owner_id: str, fencing_token: int, now: float | None) -> Iterator[tuple[sqlite3.Connection, int, float]]:
        lkey, owner, token = _req_str("lease_key", lease_key), _req_str("owner_id", owner_id), _req_token(fencing_token)
        ts = time.time() if now is None else _req_num("now", now)
        with self._write_tx() as conn:
            if conn.execute("SELECT 1 FROM operator_leases WHERE lease_key=? AND owner_id=? AND fencing_token=? AND expires_at>?", (lkey, owner, token, ts)).fetchone() is None:
                raise StaleFencingTokenError(f"stale or expired lease {lkey!r} for {owner!r} token {token}")
            yield conn, token, ts

    def _configure_and_init(self) -> None:
        conn = self._conn_or_raise()
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()
        if mode is None or str(mode[0]).lower() != "wal":
            raise StoreSchemaError("failed to enable SQLite WAL journal mode")
        for pragma in ("synchronous = FULL", "foreign_keys = ON", f"busy_timeout = {BUSY_TIMEOUT_MS}"):
            conn.execute(f"PRAGMA {pragma}")
        with self._write_tx() as tx:
            tables = {r[0] for r in tx.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if "schema_meta" in tables:
                row = tx.execute("SELECT schema_version FROM schema_meta WHERE id=1").fetchone()
                if row is None or not isinstance(row[0], int) or row[0] != SCHEMA_VERSION or not _REQUIRED_TABLES.issubset(tables):
                    raise StoreSchemaError(f"unsupported, newer, or incomplete schema version: {None if row is None else row[0]}")
                return
            if tables:
                raise StoreSchemaError("refusing to initialize non-empty database without schema_meta")
            for stmt in _SCHEMA_STMTS:
                tx.execute(stmt)
            tx.execute("INSERT INTO schema_meta (id, schema_version, updated_at) VALUES (1, ?, ?)", (SCHEMA_VERSION, time.time()))

    def schema_version(self) -> int:
        row = self._conn_or_raise().execute("SELECT schema_version FROM schema_meta WHERE id=1").fetchone()
        if row is None or not isinstance(row[0], int):
            raise StoreSchemaError("missing schema_version")
        return row[0]

    def verify_integrity(self) -> bool:
        """Verify SQLite integrity, foreign keys, required tables, and schema version."""
        conn = self._conn_or_raise()
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            ok = [r[0] for r in conn.execute("PRAGMA integrity_check")] == ["ok"] and not conn.execute("PRAGMA foreign_key_check").fetchall()
        except sqlite3.DatabaseError as exc:
            raise StoreSchemaError(f"SQLite integrity check failed: {exc}") from exc
        if not ok or not _REQUIRED_TABLES.issubset(tables) or self.schema_version() != SCHEMA_VERSION:
            raise StoreSchemaError("SQLite integrity, foreign key, or schema check failed")
        return True

    def backup_snapshot(self, dest: str | Path) -> Path:
        """Create an atomic, integrity-verified 0o600 SQLite snapshot at ``dest``."""
        conn, dest_path = self._conn_or_raise(), Path(dest)
        _fs_path(dest_path, "backup destination")
        _ensure_secure_parent(dest_path.parent)
        if os.path.lexists(dest_path):
            _assert_private(os.lstat(dest_path), dest_path)
            if os.path.samefile(dest_path, self._path):
                raise StoreValidationError("backup destination must differ from active store path")
        for s in _SIDECARS:
            sidecar = Path(f"{dest_path}{s}")
            if os.path.lexists(sidecar):
                _assert_private(os.lstat(sidecar), sidecar)
                raise StoreValidationError(f"refusing to overwrite destination with sidecar: {sidecar}")
        tmp_path = dest_path.parent / f".{dest_path.name}.{uuid.uuid4().hex}.tmp"
        os.close(_open_nofollow(tmp_path, os.O_RDWR | os.O_CREAT | os.O_EXCL))
        try:
            with closing(sqlite3.connect(str(tmp_path), isolation_level=None)) as dst:
                conn.backup(dst)
                if [r[0] for r in dst.execute("PRAGMA integrity_check")] != ["ok"]:
                    raise StoreSchemaError("backup integrity check failed")
            fd = _open_nofollow(tmp_path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_path, dest_path)
            return dest_path
        except Exception:
            if os.path.lexists(tmp_path):
                os.unlink(tmp_path)
            raise

    def acquire_lease(self, lease_key: str, owner_id: str, *, ttl_seconds: float, now: float | None = None) -> LeaseRecord:
        """Acquire/take over singleton lease; strictly increments ``fencing_token`` (same-owner re-acquire also increments; use ``renew_lease`` to keep token)."""
        key, owner = _req_str("lease_key", lease_key), _req_str("owner_id", owner_id)
        ts = time.time() if now is None else _req_num("now", now)
        expires_at = ts + _req_num("ttl_seconds", ttl_seconds, positive=True)
        with self._write_tx() as conn:
            row = conn.execute("SELECT owner_id, fencing_token, expires_at FROM operator_leases WHERE lease_key=?", (key,)).fetchone()
            if row is not None and row["owner_id"] is not None and row["expires_at"] > ts and row["owner_id"] != owner:
                raise LeaseContentionError(f"lease {key!r} held by {row['owner_id']!r}")
            token = 1 if row is None else int(row["fencing_token"]) + 1
            conn.execute(
                "INSERT INTO operator_leases (lease_key, owner_id, fencing_token, acquired_at, expires_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(lease_key) DO UPDATE SET owner_id=excluded.owner_id, fencing_token=excluded.fencing_token, acquired_at=excluded.acquired_at, expires_at=excluded.expires_at",
                (key, owner, token, ts, expires_at),
            )
        return LeaseRecord(key, owner, token, ts, expires_at)

    def renew_lease(self, lease_key: str, owner_id: str, fencing_token: int, *, ttl_seconds: float, now: float | None = None) -> LeaseRecord:
        """Extend an active lease via strict CAS while retaining its ``fencing_token``."""
        key, owner, token = _req_str("lease_key", lease_key), _req_str("owner_id", owner_id), _req_token(fencing_token)
        ts = time.time() if now is None else _req_num("now", now)
        expires_at = ts + _req_num("ttl_seconds", ttl_seconds, positive=True)
        with self._write_tx() as conn:
            if conn.execute("UPDATE operator_leases SET acquired_at=?, expires_at=? WHERE lease_key=? AND owner_id=? AND fencing_token=? AND expires_at>?", (ts, expires_at, key, owner, token, ts)).rowcount != 1:
                raise StaleFencingTokenError(f"lease {key!r} renewal rejected for {owner!r} token {token}")
        return LeaseRecord(key, owner, token, ts, expires_at)

    def release_lease(self, lease_key: str, owner_id: str, fencing_token: int) -> bool:
        """Release a lease via CAS while preserving its monotonic ``fencing_token``."""
        key, owner, token = _req_str("lease_key", lease_key), _req_str("owner_id", owner_id), _req_token(fencing_token)
        with self._write_tx() as conn:
            return conn.execute("UPDATE operator_leases SET owner_id=NULL, expires_at=0.0 WHERE lease_key=? AND owner_id=? AND fencing_token=?", (key, owner, token)).rowcount == 1

    def get_lease(self, lease_key: str) -> LeaseRecord | None:
        row = self._conn_or_raise().execute("SELECT * FROM operator_leases WHERE lease_key=?", (_req_str("lease_key", lease_key),)).fetchone()
        return None if row is None or row["owner_id"] is None else LeaseRecord(row["lease_key"], row["owner_id"], int(row["fencing_token"]), float(row["acquired_at"]), float(row["expires_at"]))

    def upsert_work_item_fenced(self, lease_key: str, owner_id: str, fencing_token: int, *, work_key: str, state: str, payload_metadata: Mapping[str, Any], now: float | None = None) -> WorkItemRecord:
        """Atomically verify active lease and upsert metadata-only work item state."""
        wkey, wstate, encoded = _req_str("work_key", work_key), _req_str("state", state), _serialize_metadata(payload_metadata)
        with self._fenced_tx(lease_key, owner_id, fencing_token, now) as (conn, token, ts):
            conn.execute(
                "INSERT INTO work_items (work_key, state, payload_metadata_json, fencing_token, updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(work_key) DO UPDATE SET state=excluded.state, payload_metadata_json=excluded.payload_metadata_json, fencing_token=excluded.fencing_token, updated_at=excluded.updated_at",
                (wkey, wstate, encoded, token, ts),
            )
        return WorkItemRecord(wkey, wstate, json.loads(encoded), token, ts)

    def get_work_item(self, work_key: str) -> WorkItemRecord | None:
        row = self._conn_or_raise().execute("SELECT * FROM work_items WHERE work_key=?", (_req_str("work_key", work_key),)).fetchone()
        return None if row is None else WorkItemRecord(row["work_key"], row["state"], json.loads(row["payload_metadata_json"]), int(row["fencing_token"]), float(row["updated_at"]))

    @staticmethod
    def _row_to_intent(row: sqlite3.Row) -> ActionIntent:
        outcome, settled = row["outcome_metadata_json"], row["settled_fencing_token"]
        return ActionIntent(row["idempotency_key"], row["work_key"], row["action_type"], row["status"], int(row["fencing_token"]), float(row["created_at"]), float(row["updated_at"]), int(settled) if settled is not None else None, json.loads(outcome) if outcome is not None else None)

    def record_action_intent_fenced(self, lease_key: str, owner_id: str, fencing_token: int, *, idempotency_key: str, work_key: str, action_type: str, now: float | None = None) -> tuple[ActionIntent, bool]:
        """Atomically record a ``pending`` intent or return the existing idempotent entry."""
        ikey, wkey, atype = _req_str("idempotency_key", idempotency_key), _req_str("work_key", work_key), _req_str("action_type", action_type)
        with self._fenced_tx(lease_key, owner_id, fencing_token, now) as (conn, token, ts):
            existing = conn.execute("SELECT * FROM action_intents WHERE idempotency_key=?", (ikey,)).fetchone()
            if existing is not None:
                if existing["work_key"] != wkey or existing["action_type"] != atype:
                    raise StoreValidationError(f"idempotency_key {ikey!r} already bound to different work/action")
                return self._row_to_intent(existing), False
            conn.execute("INSERT INTO action_intents (idempotency_key, work_key, action_type, status, fencing_token, settled_fencing_token, outcome_metadata_json, created_at, updated_at) VALUES (?,?,?,'pending',?,NULL,NULL,?,?)", (ikey, wkey, atype, token, ts, ts))
            return ActionIntent(ikey, wkey, atype, "pending", token, ts, ts), True

    def list_uncertain_intents(self, work_key: str | None = None) -> tuple[ActionIntent, ...]:
        """List non-terminal (``pending`` or ``reconciling``) action intents for recovery."""
        sql, params = "SELECT * FROM action_intents WHERE status IN ('pending','reconciling')", ()
        if work_key is not None:
            sql, params = f"{sql} AND work_key=?", (_req_str("work_key", work_key),)
        return tuple(self._row_to_intent(r) for r in self._conn_or_raise().execute(f"{sql} ORDER BY created_at ASC, idempotency_key ASC", params))

    def get_action_intent(self, idempotency_key: str) -> ActionIntent | None:
        row = self._conn_or_raise().execute("SELECT * FROM action_intents WHERE idempotency_key=?", (_req_str("idempotency_key", idempotency_key),)).fetchone()
        return None if row is None else self._row_to_intent(row)

    def settle_action_intent_fenced(self, lease_key: str, owner_id: str, fencing_token: int, *, idempotency_key: str, status: str, outcome_metadata: Mapping[str, Any] | None = None, now: float | None = None) -> ActionIntent:
        """Transition an action intent (``pending``->``reconciling``->``succeeded``/``failed``) under active lease."""
        ikey, encoded = _req_str("idempotency_key", idempotency_key), (_serialize_metadata(outcome_metadata) if outcome_metadata is not None else None)
        with self._fenced_tx(lease_key, owner_id, fencing_token, now) as (conn, token, ts):
            row = conn.execute("SELECT * FROM action_intents WHERE idempotency_key=?", (ikey,)).fetchone()
            if row is None or status not in _INTENT_TRANSITIONS.get(row["status"], frozenset()):
                raise StoreValidationError(f"invalid intent or illegal transition for {ikey!r} -> {status!r}")
            conn.execute("UPDATE action_intents SET status=?, settled_fencing_token=?, outcome_metadata_json=COALESCE(?, outcome_metadata_json), updated_at=? WHERE idempotency_key=?", (status, token, encoded, ts, ikey))
            return self._row_to_intent(conn.execute("SELECT * FROM action_intents WHERE idempotency_key=?", (ikey,)).fetchone())
