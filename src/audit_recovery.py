import hashlib
import logging
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import READ_TOOLS

log = logging.getLogger("kalshi.audit")

READ_AUDIT_EVENTS = ("tool_call", "tool_result", "tool_error")
READ_AUDIT_RETENTION_DAYS = 7
LOW_FREE_BYTES = 64 * 1024 * 1024
BLOAT_BYTES = 1 * 1024 * 1024
CORRECTNESS_TABLES = (
    "requests", "approvals", "order_states", "placement_gate",
    "controls", "oauth", "metadata",
)


def read_audit_clause():
    tools = tuple(sorted(READ_TOOLS))
    marks = ",".join("?" * len(READ_AUDIT_EVENTS))
    tool_marks = ",".join("?" * len(tools))
    sql = (f"json_extract(record, '$.event') IN ({marks}) "
           f"AND json_extract(record, '$.calling_tool') IN ({tool_marks})")
    return sql, READ_AUDIT_EVENTS + tools


def delete_old_read_audit(db, *, now=None, days=READ_AUDIT_RETENTION_DAYS):
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()
    clause, params = read_audit_clause()
    with db.connection() as c:
        c.execute(f"DELETE FROM audit WHERE {clause} AND json_extract(record, '$.timestamp') < ?",
                  (*params, cutoff))


def recover_read_audit(path: Path) -> None:
    try:
        _recover(Path(path))
    except Exception:
        log.exception("read_audit_recovery_failed")


def _recover(path: Path) -> None:
    if not path.is_file():
        return
    path.with_name(path.name + ".recovering").unlink(missing_ok=True)
    free = _free_bytes(path.parent)
    conn = sqlite3.connect(path, timeout=5)
    closed = False
    try:
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        try:
            count, nbytes = _read_stats(conn)
        except sqlite3.OperationalError:
            if free >= LOW_FREE_BYTES:
                raise
            count, nbytes = 1, BLOAT_BYTES
        if count <= 0 or not (nbytes >= BLOAT_BYTES or free < LOW_FREE_BYTES):
            return
        before = _snapshot(conn)
        if before["audit_read"] == 0:
            return
        with tempfile.TemporaryDirectory(prefix="kalshi-audit-", dir=_off_volume_dir(path)) as tmp:
            compact = Path(tmp) / "compact.sqlite3"
            conn.commit()
            conn.execute("VACUUM INTO ?", (str(compact),))
            conn.close()
            closed = True
            _prune_and_check(compact, before)
            _install_compact(compact, path)
        log.info("read_audit_recovered rows=%s bytes=%s", count, nbytes)
    finally:
        if not closed:
            conn.close()


def _read_stats(conn):
    clause, params = read_audit_clause()
    return conn.execute(
        f"SELECT count(*), coalesce(sum(length(record)), 0) FROM audit WHERE {clause}", params
    ).fetchone()


def _snapshot(conn):
    clause, params = read_audit_clause()
    snap = {table: _digest(conn, f"SELECT * FROM {table} ORDER BY rowid") for table in CORRECTNESS_TABLES}
    snap["audit_kept"] = _digest(
        conn, f"SELECT id, record FROM audit WHERE NOT ({clause}) ORDER BY id", params)
    snap["audit_read"] = conn.execute(f"SELECT count(*) FROM audit WHERE {clause}", params).fetchone()[0]
    return snap


def _digest(conn, sql, params=()):
    digest = hashlib.sha256()
    count = 0
    for row in conn.execute(sql, params):
        digest.update(repr(tuple(row)).encode())
        digest.update(b"\n")
        count += 1
    return digest.hexdigest(), count


def _prune_and_check(compact: Path, before) -> None:
    conn = sqlite3.connect(compact, timeout=5)
    try:
        conn.execute("PRAGMA temp_store=MEMORY")
        clause, params = read_audit_clause()
        conn.execute(f"DELETE FROM audit WHERE {clause}", params)
        conn.commit()
        conn.execute("VACUUM")
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("integrity_check failed")
        after = _snapshot(conn)
    finally:
        conn.close()
    for table in CORRECTNESS_TABLES:
        if after[table] != before[table]:
            raise RuntimeError(f"compaction changed {table}")
    if after["audit_kept"] != before["audit_kept"] or after["audit_read"] != 0:
        raise RuntimeError("compaction changed audit rows that must be kept")


def _install_compact(compact: Path, dest: Path) -> None:
    blob = compact.read_bytes()
    free = _free_bytes(dest.parent)
    sibling = dest.with_name(dest.name + ".recovering")
    try:
        if free >= len(blob) + 65536:
            _write_file(sibling, blob, truncate=True)
            os.replace(sibling, dest)
        elif len(blob) <= dest.stat().st_size:
            _write_file(dest, blob, truncate=False)
        else:
            # The kept database is larger than the main file, so the bytes we need are in the WAL.
            # Drop it only after the compacted copy exists off this volume.
            _drop_wal(dest)
            _write_file(dest, blob, truncate=True)
            os.chmod(dest, 0o600)
            _fsync_dir(dest.parent)
            _assert_integrity(dest)
            return
        # A leftover WAL is replayed onto the replaced file and puts the pruned rows back.
        _drop_wal(dest)
        if dest.stat().st_size != len(blob):
            _truncate(dest, len(blob))
        os.chmod(dest, 0o600)
        _fsync_dir(dest.parent)
        _assert_integrity(dest)
    finally:
        sibling.unlink(missing_ok=True)


def _drop_wal(dest: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(dest) + suffix).unlink(missing_ok=True)


def _assert_integrity(path: Path) -> None:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    finally:
        conn.close()
    if rows != [("ok",)]:
        raise RuntimeError("compacted database failed integrity_check")


def _write_file(path: Path, blob: bytes, *, truncate: bool) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        view = memoryview(blob)
        offset = 0
        while offset < len(view):
            wrote = os.write(fd, view[offset:])
            if wrote <= 0:
                raise OSError("short write installing compacted database")
            offset += wrote
        if truncate:
            os.ftruncate(fd, len(blob))
        os.fsync(fd)
    finally:
        os.close(fd)


def _truncate(path: Path, size: int) -> None:
    fd = os.open(path, os.O_WRONLY)
    try:
        os.ftruncate(fd, size)
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _free_bytes(path: Path) -> int:
    target = path if path.exists() else path.parent
    st = os.statvfs(target)
    return st.f_bavail * st.f_frsize


def _off_volume_dir(db_path: Path) -> str:
    db_dev = os.stat(db_path).st_dev
    fallback = tempfile.gettempdir()
    for candidate in ("/tmp", "/var/tmp", fallback):
        if os.path.isdir(candidate) and os.stat(candidate).st_dev != db_dev:
            return candidate
    return fallback
