"""Retention, redacted projection/export, deletion, and rollback rehearsal for OperatorStore."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
import errno
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
from typing import Any
import uuid

from code_mower.operator_store import (
    FORBIDDEN_METADATA_KEYS, SCHEMA_VERSION, LeaseRecord, OperatorStore, StoreSchemaError,
    StoreSecurityError, StoreValidationError, _REQUIRED_TABLES, _SECRET_RE, _SIDECARS,
    _anchor_fs_path, _assert_private, _ensure_secure_parent, _fsync_dir, _open_nofollow,
    _req_num, _req_str, _validate_ancestors, _validate_schema_columns,
)

PROJECTION_SCHEMA = "code_mower.operatorStoreProjection.v1"
EXPORT_SCHEMA = "code_mower.operatorStoreExport.v1"
TERMINAL_WORK_STATES = frozenset({"completed", "failed", "cancelled"})
SETTLED_INTENT_STATUSES = frozenset({"succeeded", "failed"})
UNCERTAIN_INTENT_STATUSES = frozenset({"pending", "reconciling"})
_ALL_INTENT_STATUSES = ("pending", "reconciling", "succeeded", "failed")
_ALL_LEASE_STATUSES = ("active", "in_renewal_gap", "expired", "released", "clock_skew")
_FORBIDDEN_KEYS = FORBIDDEN_METADATA_KEYS | frozenset({"apikey", "auth", "bearer", "env", "environment", "file_content", "jwt", "passwd", "source", "source_code", "stderr", "stdout", "token"})
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|[_\-\s.])(?:"
    r"secret|secrets|password|passwd|credential|credentials|api[_-]?key|apikey|private[_-]?key|"
    r"token|tokens|bearer|auth|authorization|cookie|cookies|jwt|env|environment|"
    r"prompt|prompts|transcript|transcripts|diff|diffs|patch|patches|body|raw[_-]?body|"
    r"stdout|stderr|output|outputs|source|source[_-]?code|file[_-]?content|issue[_-]?body"
    r")(?:$|[_\-\s.])"
)
_PERSONAL_PATH_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9._-])(?:"
    r"file://(?:[^/\s'\"\\]*)?/(?:(?:Users|home)/[^\s'\"/]+(?:/[^\s'\"]*)?|[A-Za-z](?::|%3a)[/\\]Users[/\\][^\s'\"/\\]+(?:[/\\][^\s'\"]*)?)"
    r"|/(?:Users|home)/[^\s'\"/]+(?:/[^\s'\"]*)?"
    r"|[A-Za-z]:[/\\]Users[/\\][^\s'\"/\\]+(?:[/\\][^\s'\"]*)?"
    r")"
)


@dataclass(frozen=True)
class StoreDeletionResult:
    lease_key: str
    deleted_work_items: int
    deleted_action_intents: int
    observed_at: float
    cutoff: float | None = None

@dataclass(frozen=True)
class RollbackRehearsalResult:
    backup_path: Path
    restore_path: Path | None
    schema_version: int
    integrity_ok: bool
    mutation_observed: bool
    state_matches_pre_mutation: bool
    pre_mutation_counts: dict[str, int]
    post_mutation_counts: dict[str, int]
    restored_counts: dict[str, int]


def _finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise StoreSchemaError(f"non-finite numeric column {name!r} in operator store")
    return float(value)

def _redact_str(value: str) -> str:
    return "[REDACTED]" if (_SECRET_RE.search(value) or _PERSONAL_PATH_RE.search(value)) else value

def _is_sensitive_key(key: str) -> bool:
    norm = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key)).lower()
    return (
        norm in _FORBIDDEN_KEYS or key.lower() in _FORBIDDEN_KEYS
        or bool(_SENSITIVE_KEY_RE.search(norm) or _SECRET_RE.search(key) or _PERSONAL_PATH_RE.search(key))
    )

def redact_metadata(value: Any, *, depth: int = 0) -> Any:
    """Recursively strip forbidden/secret keys and redact secret or personal-path values."""
    if depth > 8:
        return "[REDACTED_DEPTH]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise StoreSchemaError("non-finite float in stored metadata")
        return value
    if isinstance(value, str):
        return _redact_str(value)
    if isinstance(value, (list, tuple)):
        return [redact_metadata(item, depth=depth + 1) for item in value]
    if isinstance(value, Mapping):
        return {k: redact_metadata(value[k], depth=depth + 1) for k in sorted(k for k in value if isinstance(k, str)) if k and not _is_sensitive_key(k)}
    return "[REDACTED_TYPE]"

def _decode_redacted_json(raw: str | None, label: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise StoreSchemaError(f"corrupt JSON in {label}") from exc
    if not isinstance(parsed, Mapping):
        raise StoreSchemaError(f"expected JSON object in {label}")
    return redact_metadata(parsed)

@contextmanager
def _read_tx(store: OperatorStore) -> Iterator[sqlite3.Connection]:
    if not isinstance(store, OperatorStore):
        raise StoreValidationError("store must be an OperatorStore")
    conn = store._conn_or_raise()
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")

def _build_projection_in_tx(conn: sqlite3.Connection, now: float, lease_key: str | None) -> dict[str, Any]:
    row = conn.execute("SELECT schema_version FROM schema_meta WHERE id=1").fetchone()
    if row is None or not isinstance(row[0], int) or row[0] != SCHEMA_VERSION:
        raise StoreSchemaError("unsupported or missing schema_version")
    where, params = (" WHERE lease_key=?", (lease_key,)) if lease_key is not None else ("", ())
    lease_counts, leases = {s: 0 for s in _ALL_LEASE_STATUSES}, []
    for r in conn.execute(f"SELECT lease_key, owner_id, fencing_token, acquired_at, renew_by, expires_at FROM operator_leases{where} ORDER BY lease_key ASC", params):
        acq, ren, exp = _finite_float("acquired_at", r["acquired_at"]), _finite_float("renew_by", r["renew_by"]), _finite_float("expires_at", r["expires_at"])
        if r["owner_id"] is not None and not (acq < ren < exp):
            raise StoreSchemaError("invalid lease deadline chronology in operator store")
        status = "released" if r["owner_id"] is None else ("clock_skew" if now < acq else ("active" if now < ren else ("in_renewal_gap" if now < exp else "expired")))
        lease_counts[status] += 1
        leases.append({"lease_key": _redact_str(str(r["lease_key"])), "owner_id": None if r["owner_id"] is None else _redact_str(str(r["owner_id"])), "fencing_token": int(r["fencing_token"]), "acquired_at": acq, "renew_by": ren, "expires_at": exp, "status": status})
    wi_by_state: dict[str, int] = {}
    wi_total = wi_terminal = 0
    for r in conn.execute(f"SELECT state, COUNT(*) AS c FROM work_items{where} GROUP BY state ORDER BY state ASC", params):
        raw_state, cnt = str(r["state"]), int(r["c"])
        safe_state = _redact_str(raw_state)
        wi_by_state[safe_state] = wi_by_state.get(safe_state, 0) + cnt
        wi_total, wi_terminal = wi_total + cnt, wi_terminal + (cnt if raw_state in TERMINAL_WORK_STATES else 0)
    ai_by_status = {s: 0 for s in _ALL_INTENT_STATUSES}
    ai_total = ai_settled = ai_uncertain = 0
    for r in conn.execute(f"SELECT status, COUNT(*) AS c FROM action_intents{where} GROUP BY status ORDER BY status ASC", params):
        st_name, cnt = str(r["status"]), int(r["c"])
        if st_name not in ai_by_status:
            raise StoreSchemaError(f"unexpected action_intent status in store: {st_name!r}")
        ai_by_status[st_name], ai_total = cnt, ai_total + cnt
        ai_settled, ai_uncertain = ai_settled + (cnt if st_name in SETTLED_INTENT_STATUSES else 0), ai_uncertain + (cnt if st_name in UNCERTAIN_INTENT_STATUSES else 0)
    return {
        "schema": PROJECTION_SCHEMA, "schema_version": int(row[0]), "observed_at": now, "lease_key": None if lease_key is None else _redact_str(lease_key),
        "leases": leases, "lease_counts": lease_counts,
        "work_items": {"total": wi_total, "terminal": wi_terminal, "non_terminal": wi_total - wi_terminal, "by_state": wi_by_state},
        "action_intents": {"total": ai_total, "settled": ai_settled, "uncertain": ai_uncertain, "by_status": ai_by_status},
        "totals": {"leases": len(leases), "work_items": wi_total, "action_intents": ai_total, "rows": len(leases) + wi_total + ai_total},
    }

def build_operator_store_projection(store: OperatorStore, *, lease_key: str | None = None) -> dict[str, Any]:
    """Build a deterministic, versioned metadata-only Board/Cloud summary projection."""
    lkey = None if lease_key is None else _req_str("lease_key", lease_key)
    with _read_tx(store) as conn:
        return _build_projection_in_tx(conn, _req_num("now", store._clock()), lkey)

def prune_terminal_records(store: OperatorStore, lease: LeaseRecord, *, older_than_seconds: float) -> StoreDeletionResult:
    """Fenced retention prune of terminal work items and settled intents older than ``older_than_seconds``."""
    if not isinstance(store, OperatorStore) or not isinstance(lease, LeaseRecord):
        raise StoreValidationError("store must be an OperatorStore and lease must be a LeaseRecord")
    age = _req_num("older_than_seconds", older_than_seconds, positive=False)
    with store._fenced_tx(lease.lease_key, lease.owner_id, lease.fencing_token) as (conn, lkey, _token, ts):
        cutoff = ts - age
        if not math.isfinite(cutoff):
            raise StoreValidationError("retention cutoff must be finite")
        eligible_works = [
            r[0] for r in conn.execute(
                "SELECT work_key FROM work_items WHERE lease_key=? AND state IN ('completed','failed','cancelled') AND updated_at<? "
                "AND NOT EXISTS (SELECT 1 FROM action_intents ai WHERE ai.lease_key=work_items.lease_key "
                "AND ai.work_key=work_items.work_key AND (ai.status NOT IN ('succeeded','failed') OR ai.updated_at>=?))",
                (lkey, cutoff, cutoff),
            )
        ]
        deleted_ai = conn.execute(
            "DELETE FROM action_intents WHERE lease_key=? "
            "AND NOT EXISTS (SELECT 1 FROM work_items wi WHERE wi.lease_key=action_intents.lease_key AND wi.work_key=action_intents.work_key) "
            "AND NOT EXISTS (SELECT 1 FROM action_intents o WHERE o.lease_key=action_intents.lease_key "
            "AND o.work_key=action_intents.work_key AND (o.status NOT IN ('succeeded','failed') OR o.updated_at>=?))",
            (lkey, cutoff),
        ).rowcount
        deleted_wi = 0
        for idx in range(0, len(eligible_works), 500):
            batch = eligible_works[idx:idx + 500]
            marks = ",".join("?" * len(batch))
            deleted_ai += conn.execute(f"DELETE FROM action_intents WHERE lease_key=? AND work_key IN ({marks})", (lkey, *batch)).rowcount
            deleted_wi += conn.execute(f"DELETE FROM work_items WHERE lease_key=? AND work_key IN ({marks})", (lkey, *batch)).rowcount
        return StoreDeletionResult(lkey, deleted_wi, deleted_ai, ts, cutoff=cutoff)

def purge_lease_scope(store: OperatorStore, lease: LeaseRecord) -> StoreDeletionResult:
    """Fenced deletion of all work items and action intents belonging strictly to ``lease.lease_key``."""
    if not isinstance(store, OperatorStore) or not isinstance(lease, LeaseRecord):
        raise StoreValidationError("store must be an OperatorStore and lease must be a LeaseRecord")
    with store._fenced_tx(lease.lease_key, lease.owner_id, lease.fencing_token) as (conn, lkey, _token, ts):
        ai_n = conn.execute("DELETE FROM action_intents WHERE lease_key=?", (lkey,)).rowcount
        wi_n = conn.execute("DELETE FROM work_items WHERE lease_key=?", (lkey,)).rowcount
        return StoreDeletionResult(lkey, wi_n, ai_n, ts)

def _db_and_sidecars(path: Path) -> set[Path]:
    return {p.resolve() for p in (path, *(Path(f"{path}{s}") for s in _SIDECARS))}

def _assert_not_protected(path: Path, forbidden_bases: tuple[Path, ...], label: str) -> None:
    path_paths = (path, *(Path(f"{path}{s}") for s in _SIDECARS))
    path_group = _db_and_sidecars(path)
    for base in forbidden_bases:
        if not path_group.isdisjoint(_db_and_sidecars(base)):
            raise StoreValidationError(f"{label} must differ from active store, source, and sidecar paths")
        base_paths = (base, *(Path(f"{base}{s}") for s in _SIDECARS))
        if any(p1.exists() and p2.exists() and os.path.samefile(p1, p2) for p1 in path_paths for p2 in base_paths):
            raise StoreValidationError(f"{label} must differ from active store, source, and sidecar paths")

def _check_dest(dest_path: Path, *, forbidden_bases: tuple[Path, ...], trusted_root: Path | None, label: str) -> None:
    _validate_ancestors(dest_path.parent, trusted_root)
    try:
        _assert_private(os.lstat(dest_path), dest_path)
    except FileNotFoundError:
        pass
    _assert_not_protected(dest_path, forbidden_bases, label)
    for s in _SIDECARS:
        sidecar = Path(f"{dest_path}{s}")
        try:
            _assert_private(os.lstat(sidecar), sidecar)
        except FileNotFoundError:
            continue
        raise StoreValidationError(f"refusing to overwrite destination with sidecar: {sidecar}")

def _write_all(fd: int, data: bytes) -> None:
    view, written = memoryview(data), 0
    while written < len(view):
        written += os.write(fd, view[written:])

def _verify_sqlite_file(path: Path, *, capture: bool = False, expected_state: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    _assert_private(os.lstat(path), path)
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True, isolation_level=None)) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            ok = [r[0] for r in conn.execute("PRAGMA integrity_check")] == ["ok"] and not conn.execute("PRAGMA foreign_key_check").fetchall()
            if not ok or not _REQUIRED_TABLES.issubset(tables):
                raise StoreSchemaError("staged snapshot failed SQLite integrity, foreign key, or table check")
            row = conn.execute("SELECT schema_version FROM schema_meta WHERE id=1").fetchone()
            if row is None or not isinstance(row[0], int) or row[0] != SCHEMA_VERSION:
                raise StoreSchemaError("staged snapshot has unsupported or missing schema_version")
            _validate_schema_columns(conn)
            if capture or expected_state is not None:
                state = _capture_state_conn(conn)
                if expected_state is not None and state != expected_state:
                    raise StoreSchemaError("staged snapshot state diverged from expected baseline")
                return state if capture else None
            return None
    except sqlite3.DatabaseError as exc:
        raise StoreSchemaError(f"staged snapshot is corrupt or unreadable: {exc}") from exc

def _atomic_write_private(dest_path: Path, created_dirs: tuple[Path, ...], writer: Callable[[int], None], *, validate: Callable[[Path], None] | None = None) -> Path:
    tmp_path = dest_path.parent / f".{dest_path.name}.{uuid.uuid4().hex}.tmp"
    fd = _open_nofollow(tmp_path, os.O_RDWR | os.O_CREAT | os.O_EXCL)
    try:
        try:
            writer(fd)
            os.fsync(fd)
        finally:
            os.close(fd)
        if validate is not None:
            validate(tmp_path)
        os.replace(tmp_path, dest_path)
        for d in dict.fromkeys([dest_path.parent, *(c.parent for c in reversed(created_dirs))]):
            _fsync_dir(d)
        return dest_path
    except BaseException:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass
        raise

def export_redacted_metadata(store: OperatorStore, dest_path: str | Path, *, lease_key: str | None = None, trusted_root: str | Path | None = None) -> Path:
    """Atomically export deterministic redacted metadata-only JSON with 0o600 permissions."""
    lkey = None if lease_key is None else _req_str("lease_key", lease_key)
    dest, root = _anchor_fs_path(dest_path, "export destination"), (None if trusted_root is None else _anchor_fs_path(trusted_root, "trusted_root"))
    where, params = (" WHERE lease_key=?", (lkey,)) if lkey is not None else ("", ())
    with _read_tx(store) as conn:
        projection = _build_projection_in_tx(conn, _req_num("now", store._clock()), lkey)
        work_items = [{"work_key": _redact_str(str(r["work_key"])), "lease_key": _redact_str(str(r["lease_key"])), "state": _redact_str(str(r["state"])), "fencing_token": int(r["fencing_token"]), "updated_at": _finite_float("updated_at", r["updated_at"]), "payload_metadata": _decode_redacted_json(r["payload_metadata_json"], "payload_metadata_json")} for r in conn.execute(f"SELECT * FROM work_items{where} ORDER BY work_key ASC", params)]
        action_intents = [{"idempotency_key": _redact_str(str(r["idempotency_key"])), "lease_key": _redact_str(str(r["lease_key"])), "work_key": _redact_str(str(r["work_key"])), "action_type": _redact_str(str(r["action_type"])), "request_digest": _redact_str(str(r["request_digest"])), "status": _redact_str(str(r["status"])), "fencing_token": int(r["fencing_token"]), "settled_fencing_token": None if r["settled_fencing_token"] is None else int(r["settled_fencing_token"]), "created_at": _finite_float("created_at", r["created_at"]), "updated_at": _finite_float("updated_at", r["updated_at"]), "outcome_metadata": _decode_redacted_json(r["outcome_metadata_json"], "outcome_metadata_json")} for r in conn.execute(f"SELECT * FROM action_intents{where} ORDER BY idempotency_key ASC", params)]
    _check_dest(dest, forbidden_bases=(store.path,), trusted_root=root, label="export destination")
    encoded = (json.dumps({"schema": EXPORT_SCHEMA, "projection": projection, "work_items": work_items, "action_intents": action_intents}, allow_nan=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return _atomic_write_private(dest, _ensure_secure_parent(dest.parent, root), lambda fd: _write_all(fd, encoded))

def restore_snapshot(
    backup_path: str | Path, dest_path: str | Path, *, active_store: OperatorStore | None = None,
    trusted_root: str | Path | None = None, expected_state: Mapping[str, Any] | None = None,
) -> Path:
    """Atomically restore a verified 0o600 SQLite snapshot to ``dest_path`` with directory fsyncs."""
    src, dest = _anchor_fs_path(backup_path, "backup_path"), _anchor_fs_path(dest_path, "restore destination")
    root = None if trusted_root is None else _anchor_fs_path(trusted_root, "trusted_root")
    if active_store is not None and not isinstance(active_store, OperatorStore):
        raise StoreValidationError("active_store must be an OperatorStore")
    _validate_ancestors(src.parent, root)
    st_p = os.lstat(src.parent)
    _assert_private(st_p, src.parent, directory=True)
    if stat.S_IMODE(st_p.st_mode) & 0o077:
        raise StoreSecurityError(f"snapshot parent must be private (0700): {src.parent}")
    _assert_private(os.lstat(src), src)
    for s in _SIDECARS:
        sidecar = Path(f"{src}{s}")
        try:
            _assert_private(os.lstat(sidecar), sidecar)
        except FileNotFoundError:
            continue
        raise StoreValidationError(f"refusing to restore snapshot with journal sidecar: {sidecar}")
    if active_store is not None:
        _assert_not_protected(src, (active_store.path,), "backup_path")
    try:
        src_fd = os.open(src, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise StoreSecurityError(f"refusing symlinked snapshot source: {src}") from exc
        raise
    def _copy(dst_fd: int) -> None:
        while chunk := os.read(src_fd, 65536):
            _write_all(dst_fd, chunk)
    try:
        st_open = os.fstat(src_fd)
        _assert_private(st_open, src)
        if stat.S_IMODE(st_open.st_mode) & 0o077:
            raise StoreSecurityError(f"snapshot source must be private (0600): {src}")
        _check_dest(dest, forbidden_bases=((src,) if active_store is None else (src, active_store.path)), trusted_root=root, label="restore destination")
        return _atomic_write_private(dest, _ensure_secure_parent(dest.parent, root), _copy, validate=lambda p: _verify_sqlite_file(p, expected_state=expected_state))
    finally:
        os.close(src_fd)

def _typed_row(row: tuple[Any, ...]) -> tuple[tuple[str, Any], ...]:
    return tuple((type(v).__name__, ("nan" if math.isnan(v) else (math.copysign(1.0, v), v)) if isinstance(v, float) else v) for v in row)

def _row_sort_key(row: tuple[tuple[str, Any], ...]) -> tuple[tuple[str, str], ...]:
    return tuple((t, repr(v)) for t, v in row)

def _capture_state_conn(conn: sqlite3.Connection) -> dict[str, Any]:
    ver_row = conn.execute("SELECT schema_version FROM schema_meta WHERE id=1").fetchone()
    if ver_row is None or not isinstance(ver_row[0], int):
        raise StoreSchemaError("missing schema_version")
    uv_row, app_row = conn.execute("PRAGMA user_version").fetchone(), conn.execute("PRAGMA application_id").fetchone()
    ddl = [tuple(r) for r in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type ASC, name ASC")]
    tables: dict[str, dict[str, Any]] = {}
    for (tbl,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name ASC"):
        q = str(tbl).replace('"', '""')
        cols = [str(r[1]) for r in conn.execute(f'PRAGMA table_xinfo("{q}")')]
        col_lowers = {c.lower() for c in cols}
        alias = next((a for a in ("_rowid_", "oid", "rowid") if a not in col_lowers), None)
        col_list = ", ".join(f'"{c.replace(chr(34), chr(34) * 2)}"' for c in cols) if cols else "*"
        raw_rows = None
        if alias is not None:
            try:
                raw_rows = conn.execute(f'SELECT "{alias}", {col_list} FROM "{q}"').fetchall()
            except sqlite3.OperationalError:
                raw_rows = None
        if raw_rows is None:
            raw_rows = conn.execute(f'SELECT {col_list} FROM "{q}"').fetchall()
        rows = sorted((_typed_row(tuple(r)) for r in raw_rows), key=_row_sort_key)
        tables[str(tbl)] = {"columns": cols, "rows": rows}
    return {
        "schema_version": int(ver_row[0]), "user_version": 0 if uv_row is None else int(uv_row[0]),
        "application_id": 0 if app_row is None else int(app_row[0]), "sqlite_master": ddl, "tables": tables,
    }

def _state_counts(state: Mapping[str, Any]) -> dict[str, int]:
    t = state["tables"]
    return {
        "leases": len(t.get("operator_leases", {}).get("rows", ())),
        "work_items": len(t.get("work_items", {}).get("rows", ())),
        "action_intents": len(t.get("action_intents", {}).get("rows", ())),
    }

def _capture_state(store: OperatorStore) -> dict[str, Any]:
    with _read_tx(store) as conn:
        return _capture_state_conn(conn)

def _default_rehearsal_mutate(store: OperatorStore) -> None:
    suffix = uuid.uuid4().hex[:12]
    lkey = f"__rehearsal__/{suffix}"
    lease = store.acquire_lease(lkey, "rollback-rehearsal", ttl_seconds=60.0)
    store.upsert_work_item_fenced(lkey, lease.owner_id, lease.fencing_token, work_key=f"__rehearsal__/work/{suffix}", state="observed", payload_metadata={"rehearsal": True})
    store.release_lease(lkey, lease.owner_id, lease.fencing_token)

def rehearse_snapshot_rollback(
    store: OperatorStore, backup_path: str | Path, *, mutate_fn: Callable[[OperatorStore], None] | None = None,
    restore_path: str | Path | None = None, trusted_root: str | Path | None = None,
) -> RollbackRehearsalResult:
    """Rehearse backup_snapshot -> post-backup mutation -> isolated restore -> integrity + state equality."""
    if not isinstance(store, OperatorStore) or (mutate_fn is not None and not callable(mutate_fn)):
        raise StoreValidationError("store must be an OperatorStore and mutate_fn callable if provided")
    backup_dest, root = _anchor_fs_path(backup_path, "backup_path"), (None if trusted_root is None else _anchor_fs_path(trusted_root, "trusted_root"))
    target = None if restore_path is None else _anchor_fs_path(restore_path, "restore_path")
    _check_dest(backup_dest, forbidden_bases=(store.path,), trusted_root=root, label="backup_path")
    if target is not None:
        _check_dest(target, forbidden_bases=(store.path, backup_dest), trusted_root=root, label="restore destination")
    snap = store.backup_snapshot(backup_dest, trusted_root=root)
    pre_state = _verify_sqlite_file(snap, capture=True)
    if pre_state is None:
        raise StoreSchemaError("failed to capture snapshot baseline state")
    ephemeral_dir = Path(tempfile.mkdtemp(prefix=".rollback-rehearsal-", dir=str(snap.parent)))
    os.chmod(ephemeral_dir, 0o700)
    rehearsal_db = ephemeral_dir / "rehearsal.db"
    try:
        staged = restore_snapshot(snap, rehearsal_db, active_store=store, trusted_root=root)
        with OperatorStore(staged, clock=store._clock, trusted_root=root) as isolated:
            (mutate_fn or _default_rehearsal_mutate)(isolated)
            post_state = _capture_state(isolated)
            isolated._conn_or_raise().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        mutation_observed = post_state != pre_state
        rolled = restore_snapshot(snap, rehearsal_db, active_store=store, trusted_root=root, expected_state=pre_state)
        restored_state = _verify_sqlite_file(rolled, capture=True, expected_state=pre_state)
        if restored_state is None:
            raise StoreSchemaError("restored snapshot state diverged from pre-mutation snapshot")
        published: Path | None = None
        if target is not None:
            published = restore_snapshot(snap, target, active_store=store, trusted_root=root, expected_state=pre_state)
        return RollbackRehearsalResult(
            backup_path=snap, restore_path=published,
            schema_version=restored_state["schema_version"], integrity_ok=True, mutation_observed=mutation_observed, state_matches_pre_mutation=True,
            pre_mutation_counts=_state_counts(pre_state), post_mutation_counts=_state_counts(post_state), restored_counts=_state_counts(restored_state),
        )
    finally:
        shutil.rmtree(ephemeral_dir, ignore_errors=True)
