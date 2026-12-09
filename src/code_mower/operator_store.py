"""Durable single-tenant Operator SQLite store, singleton lease, and fenced ledger."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
from typing import Any
import uuid

SCHEMA_VERSION = 1
BUSY_TIMEOUT_MS = 5000
MAX_METADATA_BYTES = 16_384
_REQUIRED_COLUMNS: dict[str, frozenset[str]] = {
    "schema_meta": frozenset({"id", "schema_version", "updated_at"}),
    "operator_leases": frozenset({"lease_key", "owner_id", "fencing_token", "acquired_at", "renew_by", "expires_at"}),
    "work_items": frozenset({"work_key", "lease_key", "state", "payload_metadata_json", "fencing_token", "updated_at"}),
    "action_intents": frozenset({
        "idempotency_key", "lease_key", "work_key", "action_type", "request_digest", "status",
        "fencing_token", "settled_fencing_token", "outcome_metadata_json", "created_at", "updated_at",
    }),
}
_REQUIRED_KEYS: dict[str, str] = {
    "schema_meta": "id",
    "operator_leases": "lease_key",
    "work_items": "work_key",
    "action_intents": "idempotency_key",
}
_REQUIRED_TABLES = frozenset(_REQUIRED_COLUMNS)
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
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}\Z")
_SCHEMA_STMTS = (
    "CREATE TABLE schema_meta (id INTEGER PRIMARY KEY CHECK (id=1), schema_version INTEGER NOT NULL CHECK (schema_version>=1), updated_at REAL NOT NULL)",
    "CREATE TABLE operator_leases (lease_key TEXT PRIMARY KEY, owner_id TEXT, fencing_token INTEGER NOT NULL CHECK (fencing_token>=1), acquired_at REAL NOT NULL, renew_by REAL NOT NULL, expires_at REAL NOT NULL)",
    "CREATE TABLE work_items (work_key TEXT PRIMARY KEY, lease_key TEXT NOT NULL, state TEXT NOT NULL, payload_metadata_json TEXT NOT NULL, fencing_token INTEGER NOT NULL CHECK (fencing_token>=1), updated_at REAL NOT NULL)",
    "CREATE TABLE action_intents (idempotency_key TEXT PRIMARY KEY, lease_key TEXT NOT NULL, work_key TEXT NOT NULL, action_type TEXT NOT NULL, request_digest TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('pending','reconciling','succeeded','failed')), fencing_token INTEGER NOT NULL CHECK (fencing_token>=1), settled_fencing_token INTEGER, outcome_metadata_json TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)",
    "CREATE INDEX idx_action_intents_work_status ON action_intents (work_key, status)",
)


class OperatorStoreError(RuntimeError):
    """Base error for Operator durable store failures."""
class StoreSchemaError(OperatorStoreError):
    """Unsupported, newer, or corrupt store schema or SQLite integrity failure."""
class StoreSecurityError(OperatorStoreError):
    """DB path violates symlink, ownership, or permission invariants."""
class StoreValidationError(OperatorStoreError, ValueError):
    """Invalid input, metadata bound/privacy violation, or illegal transition."""
class IdempotencyConflictError(StoreValidationError):
    """Idempotency key reused with a different work key, action type, or request digest."""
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
    renew_by: float
    expires_at: float

@dataclass(frozen=True)
class WorkItemRecord:
    work_key: str
    state: str
    payload_metadata: dict[str, Any]
    fencing_token: int
    updated_at: float
    lease_key: str = ""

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
    lease_key: str = ""
    request_digest: str = ""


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

def _compute_lease_deadlines(ts: float, ttl: float, renewal: float | None) -> tuple[float, float]:
    ren = ttl / 2.0 if renewal is None else _req_num("renewal_seconds", renewal, positive=True)
    if ren >= ttl:
        raise StoreValidationError("renewal_seconds must be strictly less than ttl_seconds")
    renew_by, expires_at = ts + ren, ts + ttl
    if not (math.isfinite(renew_by) and math.isfinite(expires_at)) or not (ts < renew_by < expires_at):
        raise StoreValidationError("lease deadlines must be finite and satisfy acquired_at < renew_by < expires_at")
    return renew_by, expires_at

def _req_token(token: Any) -> int:
    if isinstance(token, bool) or not isinstance(token, int):
        raise StoreValidationError("fencing_token must be an integer")
    if token < 1:
        raise StaleFencingTokenError(f"invalid fencing_token {token}")
    return token

def _validate_meta(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        raise StoreValidationError("metadata nesting exceeds allowed depth")
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise StoreValidationError("metadata floats must be finite")
        return value
    if isinstance(value, str):
        if _SECRET_RE.search(value):
            raise StoreValidationError("metadata value contains disallowed secret-like material")
        return value
    if isinstance(value, (list, tuple)):
        return [_validate_meta(item, depth + 1) for item in value]
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, item in value.items():
            if not isinstance(k, str) or not k or len(k) > 128:
                raise StoreValidationError("metadata keys must be non-empty strings <= 128 chars")
            if _SECRET_RE.search(k):
                raise StoreValidationError("metadata key contains disallowed secret-like material")
            if k.lower() in FORBIDDEN_METADATA_KEYS:
                raise StoreValidationError(f"forbidden metadata key: {k.lower()!r}")
            out[k] = _validate_meta(item, depth + 1)
        return out
    raise StoreValidationError(f"unsupported metadata value type: {type(value).__name__}")

def _serialize_metadata(payload_metadata: Mapping[str, Any]) -> str:
    if not isinstance(payload_metadata, Mapping):
        raise StoreValidationError("payload_metadata must be a JSON object mapping")
    normalized = _validate_meta(payload_metadata)
    encoded = json.dumps(normalized, allow_nan=False, separators=(",", ":"), sort_keys=True)
    if len(encoded.encode("utf-8")) > MAX_METADATA_BYTES:
        raise StoreValidationError(f"payload_metadata exceeds {MAX_METADATA_BYTES} byte limit")
    return encoded

def _assert_private(st: os.stat_result, path: Path, *, directory: bool = False) -> None:
    ok = stat.S_ISDIR(st.st_mode) if directory else (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
    if stat.S_ISLNK(st.st_mode) or not ok or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
        raise StoreSecurityError(f"unsafe or unowned store path (symlinks/links rejected): {path}")

def _is_darwin_root_alias(path: Path) -> bool:
    return (
        sys.platform == "darwin"
        and len(path.parts) == 2
        and path.parts[0] == "/"
        and path.parts[1] in {"var", "tmp", "etc"}
        and os.readlink(path) == f"private/{path.parts[1]}"
    )

def _validate_ancestors(parent: Path, trusted_root: Path | None = None) -> None:
    if trusted_root is not None:
        root = _anchor_fs_path(trusted_root, "trusted_root")
        try:
            st_r = os.lstat(root)
        except FileNotFoundError as exc:
            raise StoreSecurityError(f"trusted_root does not exist: {root}") from exc
        if stat.S_ISLNK(st_r.st_mode) or not stat.S_ISDIR(st_r.st_mode):
            raise StoreSecurityError(f"trusted_root must be a real directory: {root}")
        try:
            rel = parent.relative_to(root)
        except ValueError as exc:
            raise StoreSecurityError(f"store path {parent} escapes trusted_root {root}") from exc
        cur, parts, allow_darwin = root, rel.parts, False
    else:
        cur, parts, allow_darwin = Path(parent.anchor), parent.parts[1:], True
    for part in parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(st.st_mode):
            if allow_darwin and _is_darwin_root_alias(cur):
                continue
            raise StoreSecurityError(f"store path traverses symlinked ancestor directory: {cur}")
        if not stat.S_ISDIR(st.st_mode):
            raise StoreSecurityError(f"store path traverses non-directory ancestor: {cur}")

def _ensure_secure_parent(parent: Path, trusted_root: Path | None = None) -> tuple[Path, ...]:
    _validate_ancestors(parent, trusted_root)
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
    created_dirs: list[Path] = []
    created_set: set[Path] = set()
    for d in reversed(missing):
        try:
            os.mkdir(d, 0o700)
            created_dirs.append(d)
            created_set.add(d)
        except FileExistsError:
            pass
        st_d = os.lstat(d)
        _assert_private(st_d, d, directory=True)
        if d in created_set:
            if stat.S_IMODE(st_d.st_mode) != 0o700:
                os.chmod(d, 0o700)
        elif stat.S_IMODE(st_d.st_mode) & 0o077:
            raise StoreSecurityError(f"existing store directory must be private (0700): {d}")
    if parent not in created_set:
        st_p = os.lstat(parent)
        _assert_private(st_p, parent, directory=True)
        if stat.S_IMODE(st_p.st_mode) & 0o077:
            raise StoreSecurityError(f"existing store directory must be private (0700): {parent}")
    return tuple(created_dirs)

def _harden_existing_file(path: Path) -> None:
    try:
        st = os.lstat(path)
        _assert_private(st, path)
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.chmod(path, 0o600)
    except FileNotFoundError:
        return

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
    except BaseException:
        os.close(fd)
        raise

def _fsync_dir(directory: Path) -> None:
    if os.name != "posix":
        return
    try:
        dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise StoreSecurityError(f"refusing symlinked directory: {directory}") from exc
        raise
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)

def _anchor_fs_path(path: str | Path, label: str) -> Path:
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw or raw == ":memory:" or raw.startswith("file:"):
        raise StoreValidationError(f"{label} must be a local filesystem path")
    return Path(os.path.abspath(raw))

def _validate_schema_columns(conn: sqlite3.Connection) -> None:
    for table, required in _REQUIRED_COLUMNS.items():
        info = conn.execute(f"PRAGMA table_info({table})").fetchall()
        cols = {r[1] for r in info}
        if not required.issubset(cols):
            raise StoreSchemaError(f"incomplete schema columns for table {table!r}")
        key_col = _REQUIRED_KEYS[table]
        pk_cols = tuple(r[1] for r in sorted((r for r in info if r[5] > 0), key=lambda r: r[5]))
        unique_cols: set[tuple[str, ...]] = set()
        for idx in conn.execute(f"PRAGMA index_list({table})").fetchall():
            if idx[2] == 1 and idx[4] == 0:
                escaped = str(idx[1]).replace('"', '""')
                idx_info = conn.execute(f'PRAGMA index_info("{escaped}")').fetchall()
                unique_cols.add(tuple(r[2] for r in sorted(idx_info, key=lambda r: r[0])))
        if pk_cols != (key_col,) and (key_col,) not in unique_cols:
            raise StoreSchemaError(f"missing PRIMARY KEY or UNIQUE constraint on {table}.{key_col}")


class OperatorStore:
    """Durable single-tenant SQLite store with singleton leases and fenced CAS writes."""

    def __init__(self, db_path: str | Path, *, clock: Callable[[], float] = time.time, trusted_root: str | Path | None = None) -> None:
        if not callable(clock):
            raise StoreValidationError("clock must be callable")
        self._path = _anchor_fs_path(db_path, "db_path")
        self._clock = clock
        self._trusted_root = None if trusted_root is None else _anchor_fs_path(trusted_root, "trusted_root")
        _ensure_secure_parent(self._path.parent, self._trusted_root)
        for s in _SIDECARS:
            _harden_existing_file(Path(f"{self._path}{s}"))
        if os.path.lexists(self._path):
            _harden_existing_file(self._path)
        else:
            try:
                os.close(_open_nofollow(self._path, os.O_RDWR | os.O_CREAT | os.O_EXCL))
            except FileExistsError:
                _harden_existing_file(self._path)
        self._conn: sqlite3.Connection | None = sqlite3.connect(str(self._path), timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        try:
            self._configure_and_init()
            for s in _SIDECARS:
                _harden_existing_file(Path(f"{self._path}{s}"))
        except sqlite3.DatabaseError as exc:
            self.close()
            raise StoreSchemaError(f"corrupt or unreadable SQLite store: {exc}") from exc
        except BaseException:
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
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    @contextmanager
    def _fenced_tx(self, lease_key: str, owner_id: str, fencing_token: int) -> Iterator[tuple[sqlite3.Connection, str, int, float]]:
        lkey, owner, token = _req_str("lease_key", lease_key), _req_str("owner_id", owner_id), _req_token(fencing_token)
        with self._write_tx() as conn:
            ts = _req_num("now", self._clock())
            if conn.execute(
                "SELECT 1 FROM operator_leases WHERE lease_key=? AND owner_id=? AND fencing_token=? AND acquired_at<=? AND renew_by>? AND expires_at>?",
                (lkey, owner, token, ts, ts, ts),
            ).fetchone() is None:
                raise StaleFencingTokenError(f"stale, past-renew_by, or expired lease {lkey!r} for {owner!r} token {token}")
            yield conn, lkey, token, ts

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
                _validate_schema_columns(tx)
                if [r[0] for r in tx.execute("PRAGMA integrity_check")] != ["ok"] or tx.execute("PRAGMA foreign_key_check").fetchall():
                    raise StoreSchemaError("SQLite integrity or foreign key check failed on open")
                return
            if tables:
                raise StoreSchemaError("refusing to initialize non-empty database without schema_meta")
            for stmt in _SCHEMA_STMTS:
                tx.execute(stmt)
            tx.execute("INSERT INTO schema_meta (id, schema_version, updated_at) VALUES (1, ?, ?)", (SCHEMA_VERSION, _req_num("now", self._clock())))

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
        _validate_schema_columns(conn)
        return True

    def backup_snapshot(self, dest: str | Path, *, trusted_root: str | Path | None = None) -> Path:
        """Create an atomic, integrity-verified 0o600 SQLite snapshot at ``dest``."""
        conn, dest_path = self._conn_or_raise(), _anchor_fs_path(dest, "backup destination")
        root = None if trusted_root is None else _anchor_fs_path(trusted_root, "trusted_root")
        created_dirs = _ensure_secure_parent(dest_path.parent, root)
        try:
            _assert_private(os.lstat(dest_path), dest_path)
        except FileNotFoundError:
            pass
        active_paths = (self._path, *(Path(f"{self._path}{s}") for s in _SIDECARS))
        dest_resolved = dest_path.resolve()
        if any(dest_resolved == p.resolve() for p in active_paths) or (
            dest_path.exists() and any(p.exists() and os.path.samefile(dest_path, p) for p in active_paths)
        ):
            raise StoreValidationError("backup destination must differ from active store and sidecar paths")
        for s in _SIDECARS:
            sidecar = Path(f"{dest_path}{s}")
            try:
                _assert_private(os.lstat(sidecar), sidecar)
            except FileNotFoundError:
                continue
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
            dirs_to_sync: list[Path] = [dest_path.parent]
            for created_dir in reversed(created_dirs):
                if created_dir.parent not in dirs_to_sync:
                    dirs_to_sync.append(created_dir.parent)
            for directory in dirs_to_sync:
                _fsync_dir(directory)
            return dest_path
        except BaseException:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            raise

    def acquire_lease(self, lease_key: str, owner_id: str, *, ttl_seconds: float, renewal_seconds: float | None = None) -> LeaseRecord:
        """Acquire/take over singleton lease; strictly increments ``fencing_token``.

        Chronology satisfies ``acquired_at < renew_by < expires_at``: fenced writes
        require ``acquired_at <= now < renew_by``; renewal is allowed before
        ``expires_at``; takeover by a new owner is only allowed once ``now >= expires_at``.
        """
        key, owner, ttl = _req_str("lease_key", lease_key), _req_str("owner_id", owner_id), _req_num("ttl_seconds", ttl_seconds, positive=True)
        with self._write_tx() as conn:
            ts = _req_num("now", self._clock())
            renew_by, expires_at = _compute_lease_deadlines(ts, ttl, renewal_seconds)
            row = conn.execute("SELECT owner_id, fencing_token, expires_at FROM operator_leases WHERE lease_key=?", (key,)).fetchone()
            if row is not None and row["owner_id"] is not None and row["expires_at"] > ts and row["owner_id"] != owner:
                raise LeaseContentionError(f"lease {key!r} held by {row['owner_id']!r}")
            token = 1 if row is None else int(row["fencing_token"]) + 1
            conn.execute(
                "INSERT INTO operator_leases (lease_key, owner_id, fencing_token, acquired_at, renew_by, expires_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(lease_key) DO UPDATE SET owner_id=excluded.owner_id, fencing_token=excluded.fencing_token, acquired_at=excluded.acquired_at, renew_by=excluded.renew_by, expires_at=excluded.expires_at",
                (key, owner, token, ts, renew_by, expires_at),
            )
        return LeaseRecord(key, owner, token, ts, renew_by, expires_at)

    def renew_lease(self, lease_key: str, owner_id: str, fencing_token: int, *, ttl_seconds: float, renewal_seconds: float | None = None) -> LeaseRecord:
        """Extend an active lease before ``expires_at`` via strict CAS while retaining ``fencing_token``."""
        key, owner, token, ttl = _req_str("lease_key", lease_key), _req_str("owner_id", owner_id), _req_token(fencing_token), _req_num("ttl_seconds", ttl_seconds, positive=True)
        with self._write_tx() as conn:
            ts = _req_num("now", self._clock())
            renew_by, expires_at = _compute_lease_deadlines(ts, ttl, renewal_seconds)
            if conn.execute(
                "UPDATE operator_leases SET acquired_at=?, renew_by=?, expires_at=? WHERE lease_key=? AND owner_id=? AND fencing_token=? AND acquired_at<=? AND expires_at>?",
                (ts, renew_by, expires_at, key, owner, token, ts, ts),
            ).rowcount != 1:
                raise StaleFencingTokenError(f"lease {key!r} renewal rejected for {owner!r} token {token}")
        return LeaseRecord(key, owner, token, ts, renew_by, expires_at)

    def release_lease(self, lease_key: str, owner_id: str, fencing_token: int) -> bool:
        """Release a lease via CAS while preserving its monotonic ``fencing_token``."""
        key, owner, token = _req_str("lease_key", lease_key), _req_str("owner_id", owner_id), _req_token(fencing_token)
        with self._write_tx() as conn:
            return conn.execute("UPDATE operator_leases SET owner_id=NULL, acquired_at=0.0, renew_by=0.0, expires_at=0.0 WHERE lease_key=? AND owner_id=? AND fencing_token=?", (key, owner, token)).rowcount == 1

    def get_lease(self, lease_key: str) -> LeaseRecord | None:
        row = self._conn_or_raise().execute("SELECT * FROM operator_leases WHERE lease_key=?", (_req_str("lease_key", lease_key),)).fetchone()
        return None if row is None or row["owner_id"] is None else LeaseRecord(row["lease_key"], row["owner_id"], int(row["fencing_token"]), float(row["acquired_at"]), float(row["renew_by"]), float(row["expires_at"]))

    def _assert_work_scope(self, conn: sqlite3.Connection, wkey: str, lkey: str) -> None:
        for tbl in ("work_items", "action_intents"):
            foreign = conn.execute(f"SELECT lease_key FROM {tbl} WHERE work_key=? AND lease_key!=? LIMIT 1", (wkey, lkey)).fetchone()
            if foreign is not None:
                raise StaleFencingTokenError(f"work_key {wkey!r} is bound to lease {foreign['lease_key']!r}, not {lkey!r}")

    def upsert_work_item_fenced(self, lease_key: str, owner_id: str, fencing_token: int, *, work_key: str, state: str, payload_metadata: Mapping[str, Any]) -> WorkItemRecord:
        """Atomically verify active lease and lease scope, then upsert metadata-only work item."""
        wkey, wstate, encoded = _req_str("work_key", work_key), _req_str("state", state), _serialize_metadata(payload_metadata)
        with self._fenced_tx(lease_key, owner_id, fencing_token) as (conn, lkey, token, ts):
            self._assert_work_scope(conn, wkey, lkey)
            cur = conn.execute(
                "INSERT INTO work_items (work_key, lease_key, state, payload_metadata_json, fencing_token, updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(work_key) DO UPDATE SET state=excluded.state, payload_metadata_json=excluded.payload_metadata_json, fencing_token=excluded.fencing_token, updated_at=excluded.updated_at WHERE work_items.lease_key=excluded.lease_key",
                (wkey, lkey, wstate, encoded, token, ts),
            )
            if cur.rowcount != 1:
                raise StaleFencingTokenError(f"work_key {wkey!r} is owned by a different lease scope than {lkey!r}")
        return WorkItemRecord(wkey, wstate, json.loads(encoded), token, ts, lkey)

    def get_work_item(self, work_key: str) -> WorkItemRecord | None:
        row = self._conn_or_raise().execute("SELECT * FROM work_items WHERE work_key=?", (_req_str("work_key", work_key),)).fetchone()
        return None if row is None else WorkItemRecord(row["work_key"], row["state"], json.loads(row["payload_metadata_json"]), int(row["fencing_token"]), float(row["updated_at"]), row["lease_key"])

    @staticmethod
    def _row_to_intent(row: sqlite3.Row) -> ActionIntent:
        outcome, settled = row["outcome_metadata_json"], row["settled_fencing_token"]
        return ActionIntent(row["idempotency_key"], row["work_key"], row["action_type"], row["status"], int(row["fencing_token"]), float(row["created_at"]), float(row["updated_at"]), int(settled) if settled is not None else None, json.loads(outcome) if outcome is not None else None, row["lease_key"], row["request_digest"])

    @staticmethod
    def _compute_request_digest(work_key: str, action_type: str, request_payload: Mapping[str, Any] | None, request_digest: str | None) -> str:
        if request_digest is not None and (not isinstance(request_digest, str) or not _DIGEST_RE.fullmatch(request_digest)):
            raise StoreValidationError("request_digest must be a 64-char lowercase hex sha256 digest")
        if request_payload is not None or request_digest is None:
            payload_json = "{}" if request_payload is None else _serialize_metadata(request_payload)
            canonical = json.dumps({"action_type": action_type, "payload": json.loads(payload_json), "work_key": work_key}, allow_nan=False, separators=(",", ":"), sort_keys=True)
            computed = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if request_digest is not None and request_digest != computed:
                raise StoreValidationError("request_digest does not match request_payload")
            return computed
        return request_digest

    def record_action_intent_fenced(self, lease_key: str, owner_id: str, fencing_token: int, *, idempotency_key: str, work_key: str, action_type: str, request_payload: Mapping[str, Any] | None = None, request_digest: str | None = None) -> tuple[ActionIntent, bool]:
        """Atomically record a ``pending`` intent bound to ``lease_key`` and ``request_digest`` or return the matching existing entry."""
        ikey, wkey, atype = _req_str("idempotency_key", idempotency_key), _req_str("work_key", work_key), _req_str("action_type", action_type)
        digest = self._compute_request_digest(wkey, atype, request_payload, request_digest)
        with self._fenced_tx(lease_key, owner_id, fencing_token) as (conn, lkey, token, ts):
            self._assert_work_scope(conn, wkey, lkey)
            existing = conn.execute("SELECT * FROM action_intents WHERE idempotency_key=?", (ikey,)).fetchone()
            if existing is not None:
                if existing["lease_key"] != lkey:
                    raise StaleFencingTokenError(f"idempotency_key {ikey!r} belongs to lease {existing['lease_key']!r}, not {lkey!r}")
                if existing["work_key"] != wkey or existing["action_type"] != atype or existing["request_digest"] != digest:
                    raise IdempotencyConflictError(f"idempotency_key {ikey!r} already bound to different work/action/request_digest")
                return self._row_to_intent(existing), False
            conn.execute("INSERT INTO action_intents (idempotency_key, lease_key, work_key, action_type, request_digest, status, fencing_token, settled_fencing_token, outcome_metadata_json, created_at, updated_at) VALUES (?,?,?,?,?,'pending',?,NULL,NULL,?,?)", (ikey, lkey, wkey, atype, digest, token, ts, ts))
            return ActionIntent(ikey, wkey, atype, "pending", token, ts, ts, lease_key=lkey, request_digest=digest), True

    def list_uncertain_intents(self, work_key: str | None = None, *, lease_key: str | None = None) -> tuple[ActionIntent, ...]:
        """List non-terminal (``pending`` or ``reconciling``) action intents for recovery."""
        clauses, params = ["status IN ('pending','reconciling')"], []
        if work_key is not None:
            clauses.append("work_key=?")
            params.append(_req_str("work_key", work_key))
        if lease_key is not None:
            clauses.append("lease_key=?")
            params.append(_req_str("lease_key", lease_key))
        sql = f"SELECT * FROM action_intents WHERE {' AND '.join(clauses)} ORDER BY created_at ASC, idempotency_key ASC"
        return tuple(self._row_to_intent(r) for r in self._conn_or_raise().execute(sql, tuple(params)))

    def get_action_intent(self, idempotency_key: str) -> ActionIntent | None:
        row = self._conn_or_raise().execute("SELECT * FROM action_intents WHERE idempotency_key=?", (_req_str("idempotency_key", idempotency_key),)).fetchone()
        return None if row is None else self._row_to_intent(row)

    def settle_action_intent_fenced(self, lease_key: str, owner_id: str, fencing_token: int, *, idempotency_key: str, status: str, outcome_metadata: Mapping[str, Any] | None = None) -> ActionIntent:
        """Transition an action intent (``pending``->``reconciling``->``succeeded``/``failed``) under its owning lease."""
        ikey, encoded = _req_str("idempotency_key", idempotency_key), (_serialize_metadata(outcome_metadata) if outcome_metadata is not None else None)
        with self._fenced_tx(lease_key, owner_id, fencing_token) as (conn, lkey, token, ts):
            row = conn.execute("SELECT * FROM action_intents WHERE idempotency_key=?", (ikey,)).fetchone()
            if row is None:
                raise StoreValidationError(f"unknown action intent: {ikey!r}")
            if row["lease_key"] != lkey:
                raise StaleFencingTokenError(f"idempotency_key {ikey!r} belongs to lease {row['lease_key']!r}, not {lkey!r}")
            if status not in _INTENT_TRANSITIONS.get(row["status"], frozenset()):
                raise StoreValidationError(f"illegal intent transition for {ikey!r}: {row['status']!r} -> {status!r}")
            cur = conn.execute("UPDATE action_intents SET status=?, settled_fencing_token=?, outcome_metadata_json=COALESCE(?, outcome_metadata_json), updated_at=? WHERE idempotency_key=? AND lease_key=?", (status, token, encoded, ts, ikey, lkey))
            if cur.rowcount != 1:
                raise StaleFencingTokenError(f"settlement rejected for {ikey!r} under lease {lkey!r}")
            return self._row_to_intent(conn.execute("SELECT * FROM action_intents WHERE idempotency_key=?", (ikey,)).fetchone())
