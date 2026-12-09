"""Copy the core mailbox from a read-only PostgreSQL snapshot to a fresh SQLite file."""

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from mailbox_store import (
    IDENTIFIER, MAX_SQLITE_INTEGER, REPORTED_STATUSES, SHA256, SYSTEM_EVENT_PREFIX,
    Store, _hash, _json,
)


TABLES = {
    "jobs": ("job_id", "payload_hash", "payload_json", "recipient", "created_at",
             "status", "cancel_requested", "latest_result_version"),
    "events": ("cursor", "event_id", "job_id", "event_type", "request_hash", "data_json", "created_at"),
    "results": ("job_id", "version", "status", "result_json", "result_hash", "event_id", "created_at"),
}
ORDER = {"jobs": "job_id", "events": "cursor", "results": "job_id, version"}
BATCH = 32


def fingerprint(rows):
    digest = hashlib.sha256()
    count = 0
    for row in rows:
        digest.update(_json(tuple(row)).encode("utf-8") + b"\n")
        count += 1
    return {"count": count, "sha256": digest.hexdigest()}


@contextmanager
def pg_snapshot(engine):
    with engine.begin() as pg:
        pg.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        yield pg


@contextmanager
def sqlite_snapshot(path):
    path = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        yield conn


def _bound_int(value, minimum=0):
    return type(value) is int and minimum <= value <= MAX_SQLITE_INTEGER


def _sequence_state(pg, sequence_oid):
    if sequence_oid is None:
        return None
    namespace, name, increment, cycle = pg.exec_driver_sql("""
        SELECT n.nspname, c.relname, s.seqincrement, s.seqcycle
        FROM pg_catalog.pg_sequence s JOIN pg_catalog.pg_class c ON c.oid=s.seqrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE c.oid=%s
    """, (sequence_oid,)).one()
    if increment != 1 or cycle:
        raise ValueError("event cursor sequence must be monotonic and advance by one")
    quote = pg.dialect.identifier_preparer.quote_identifier
    last, called = pg.exec_driver_sql(f"SELECT last_value, is_called FROM {quote(namespace)}.{quote(name)}").one()
    if not _bound_int(last, 1) or type(called) is not bool:
        raise ValueError("unrecognized event cursor sequence")
    return {"last_value": last, "is_called": called, "reserved_through": last if called else last - 1}


def _object(raw):
    value = json.loads(raw)
    if not isinstance(value, dict) or _json(value) != raw:
        raise ValueError("stored mailbox JSON is not a canonical object")
    return value


def _validate_row(table, row):
    if table == "jobs":
        job_id, digest, raw, recipient, _, status, cancelled, latest = row
        payload = _object(raw)
        if (not IDENTIFIER.fullmatch(job_id) or _hash(raw) != digest or recipient != payload.get("recipient")
                or status not in (REPORTED_STATUSES | {"PERSISTED"}) or type(cancelled) is not int
                or cancelled not in (0, 1) or not _bound_int(latest)):
            raise ValueError("invalid persisted job")
        return len(raw.encode("utf-8"))
    if table == "results":
        job_id, version, status, raw, digest, event_id, _ = row
        _object(raw)
        if (not IDENTIFIER.fullmatch(job_id) or not _bound_int(version, 1) or status not in REPORTED_STATUSES
                or _hash(raw) != digest or not IDENTIFIER.fullmatch(event_id)
                or event_id.startswith(SYSTEM_EVENT_PREFIX)):
            raise ValueError("invalid published result")
        return len(raw.encode("utf-8"))
    cursor, event, job_id, kind, request_hash, raw, _ = row
    data = _object(raw)
    if not _bound_int(cursor, 1) or not IDENTIFIER.fullmatch(event) or not IDENTIFIER.fullmatch(job_id):
        raise ValueError("invalid mailbox event cursor or ID")
    request = {"job_id": job_id}
    if kind == "JOB_PERSISTED":
        if (event != SYSTEM_EVENT_PREFIX + _hash(job_id) or data.get("status") != "PERSISTED"
                or set(data) != {"payload_hash", "status"}):
            raise ValueError("invalid submission event")
        request.update(payload_hash=data["payload_hash"])
    elif event.startswith(SYSTEM_EVENT_PREFIX):
        raise ValueError("non-submission event uses the reserved namespace")
    elif kind == "RESULT_REPORTED":
        if (set(data) != {"version", "status", "result_hash"} or data["status"] not in REPORTED_STATUSES
                or not _bound_int(data["version"], 1) or not SHA256.fullmatch(data["result_hash"])):
            raise ValueError("invalid result event")
        request.update(status=data["status"], result_hash=data["result_hash"])
    elif kind == "CANCEL_REQUESTED" and not data:
        request.update(event_type=kind)
    elif kind == "RESULT_READ_ACKNOWLEDGED":
        if (set(data) != {"version", "result_hash"} or not _bound_int(data["version"], 1)
                or not SHA256.fullmatch(data["result_hash"])):
            raise ValueError("invalid result acknowledgement")
        request.update(data)
    else:
        raise ValueError("unknown mailbox event or invalid cancellation")
    if _hash(_json(request)) != request_hash:
        raise ValueError("invalid event idempotency hash")
    return 0


def _scan(conn, backend, target=None):
    stats = {"tables": {}, "max_event_cursor": 0, "max_content_bytes": 0}
    for table, fields in TABLES.items():
        order = ORDER[table]
        if backend == "postgresql":
            order = order.replace("job_id", 'job_id COLLATE "C"')
            rows = conn.exec_driver_sql(f"SELECT * FROM {table} ORDER BY {order}",
                                       execution_options={"stream_results": True, "max_row_buffer": BATCH})
            columns = tuple(rows.keys())
        else:
            rows = conn.execute(f"SELECT * FROM {table} ORDER BY {order}")
            columns = tuple(part[0] for part in rows.description)
        if columns != fields:
            raise ValueError("unexpected core mailbox columns")

        def measured():
            if target is not None:
                insert = f"INSERT INTO {table} ({', '.join(fields)}) VALUES ({', '.join('?' for _ in fields)})"
            while chunk := rows.fetchmany(BATCH):
                converted = []
                for record in chunk:
                    row = tuple(record)
                    if table == "jobs" and backend == "postgresql":
                        row = (*row[:3], bytes(row[3]).decode("utf-8"), *row[4:])
                    stats["max_content_bytes"] = max(stats["max_content_bytes"], _validate_row(table, row))
                    if table == "events":
                        stats["max_event_cursor"] = row[0]
                    converted.append(row)
                    yield row
                if target is not None:
                    target.executemany(insert, converted)

        stats["tables"][table] = fingerprint(measured())
    return stats


def _report(stats, high, **internal):
    if not _bound_int(high) or high < stats["max_event_cursor"]:
        raise ValueError("cursor high-water mark is below persisted event rows")
    core = {**stats, "cursor_high_watermark": high, "cursor_gaps": high - stats["tables"]["events"]["count"]}
    return {**core, **internal, "schema_version": 1, "core_sha256": _hash(_json(core))}


def _pg_report(pg, target=None):
    platform, sequence_oid = pg.exec_driver_sql("""
        SELECT value, pg_get_serial_sequence('events', 'cursor')::regclass::oid
        FROM platform_cursors WHERE stream='mailbox'
    """).one()
    sequence = _sequence_state(pg, sequence_oid)
    stats = _scan(pg, "postgresql", target)
    if sequence_oid is not None and sequence != _sequence_state(pg, sequence_oid):
        raise ValueError("PostgreSQL event sequence moved during fingerprint")
    if not _bound_int(platform) or platform < stats["max_event_cursor"]:
        raise ValueError("PostgreSQL mailbox watermark is below persisted events")
    return _report(stats, max(platform, sequence["reserved_through"] if sequence else 0),
                   backend="postgresql", platform_cursor=platform, pg_sequence=sequence)


def postgres_fingerprint(engine):
    """One snapshot with ordered streaming and no writer row locks."""
    with pg_snapshot(engine) as pg:
        return _pg_report(pg)


def _sqlite_report(conn):
    stats = _scan(conn, "sqlite")
    entries = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchall()
    if len(entries) > 1:
        raise ValueError("duplicate SQLite events sequence")
    high = entries[0][0] if entries else 0
    size = conn.execute("PRAGMA page_size").fetchone()[0]
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    return _report(stats, high, backend="sqlite", sqlite_sequence=high, allocated_bytes=size * pages)


def sqlite_fingerprint(path):
    """No initialization, PRAGMA writes or PostgreSQL connection."""
    with sqlite_snapshot(path) as conn:
        return _sqlite_report(conn)


def _verify_relationships(conn):
    if tuple(conn.execute("PRAGMA integrity_check(1)").fetchone() or ()) != ("ok",):
        raise ValueError("SQLite integrity check failed")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("SQLite mailbox foreign keys failed")
    if conn.execute("""
        WITH versions AS (SELECT job_id, COUNT(*) AS n, MAX(version) AS high FROM results GROUP BY job_id)
        SELECT 1 FROM jobs j LEFT JOIN versions v ON v.job_id=j.job_id
        LEFT JOIN results latest ON latest.job_id=j.job_id AND latest.version=j.latest_result_version
        WHERE j.latest_result_version<>COALESCE(v.n,0) OR j.latest_result_version<>COALESCE(v.high,0)
           OR j.status<>COALESCE(latest.status,'PERSISTED') OR j.cancel_requested<>(EXISTS
               (SELECT 1 FROM events e WHERE e.job_id=j.job_id AND e.event_type='CANCEL_REQUESTED'))
           OR NOT EXISTS (SELECT 1 FROM events e WHERE e.job_id=j.job_id AND e.event_type='JOB_PERSISTED'
                    AND json_extract(e.data_json,'$.payload_hash')=j.payload_hash)
        LIMIT 1
    """).fetchone():
        raise ValueError("job version, status, cancellation or submission linkage differs")
    if conn.execute("""
        SELECT 1 FROM results r JOIN events e USING (event_id)
        WHERE e.job_id<>r.job_id OR e.event_type<>'RESULT_REPORTED' OR e.created_at<>r.created_at
           OR json_extract(e.data_json,'$.version') IS NOT r.version
           OR json_extract(e.data_json,'$.status') IS NOT r.status
           OR json_extract(e.data_json,'$.result_hash') IS NOT r.result_hash
        UNION ALL
        SELECT 1 FROM events e WHERE e.event_type='RESULT_REPORTED' AND NOT EXISTS
                (SELECT 1 FROM results r WHERE r.event_id=e.event_id)
        UNION ALL
        SELECT 1 FROM events e WHERE e.event_type='RESULT_READ_ACKNOWLEDGED' AND NOT EXISTS
                (SELECT 1 FROM results r WHERE r.job_id=e.job_id
                   AND r.version=json_extract(e.data_json,'$.version')
                   AND r.result_hash=json_extract(e.data_json,'$.result_hash'))
        LIMIT 1
    """).fetchone():
        raise ValueError("result or read-acknowledgement event linkage differs")


def _compare(source, target):
    if source["core_sha256"] != target["core_sha256"]:
        raise ValueError("SQLite core tables or event cursor differ from PostgreSQL")
    return {"source": source, "target": target, "verified": True}


def verify_to_sqlite(engine, path):
    with sqlite_snapshot(path) as conn:
        target = _sqlite_report(conn)
        _verify_relationships(conn)
    return _compare(postgres_fingerprint(engine), target)


def _unused(path):
    for suffix in ("", "-journal", "-wal", "-shm"):
        if os.path.lexists(str(path) + suffix):
            raise FileExistsError("new SQLite target or a sidecar already exists")


def import_new_sqlite(engine, target, *, max_database_bytes=268435456, max_payload_bytes=1048576,
                      max_jobs=10000):
    """Build and verify a protected candidate on the same filesystem, then publish without overwriting."""
    target = Path(target)
    target = target.parent.resolve(strict=True) / target.name
    _unused(target)
    with TemporaryDirectory(prefix=".mailbox-cutover-", dir=target.parent) as directory:
        staging = Path(directory) / "mailbox.sqlite3"
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        store = Store(staging, max_database_bytes=max_database_bytes, max_payload_bytes=max_payload_bytes,
                      max_jobs=max_jobs)
        with pg_snapshot(engine) as pg, store._transaction() as conn:
            source = _pg_report(pg, target=conn)
            high = source["cursor_high_watermark"]
            if (source["tables"]["jobs"]["count"] > max_jobs or source["max_content_bytes"] > max_payload_bytes
                    or high >= MAX_SQLITE_INTEGER):
                raise ValueError("mailbox exceeds configured content, job or cursor capacity")
            if not conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='events'", (high,)).rowcount:
                conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES ('events',?)", (high,))
            _verify_relationships(conn)
        target_report = sqlite_fingerprint(staging)
        if target_report["allocated_bytes"] > max_database_bytes:
            raise ValueError("SQLite file exceeds configured byte capacity")
        receipt = _compare(source, target_report)
        _unused(target)
        with staging.open("rb") as file:
            os.fsync(file.fileno())
        os.link(staging, target, follow_symlinks=False)
        fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return {**receipt, "created": True,
            "capacity": {"max_database_bytes": max_database_bytes, "max_payload_bytes": max_payload_bytes,
                         "max_jobs": max_jobs}}
