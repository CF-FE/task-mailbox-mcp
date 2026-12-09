"""Isolated migration checks with a small PostgreSQL read-protocol fixture."""

from contextlib import contextmanager
import importlib.util
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from mailbox_store import Store, _hash, _json
from platform_service.mailbox_cutover import import_new_sqlite, postgres_fingerprint, sqlite_fingerprint, verify_to_sqlite


class Query:
    def __init__(self, cursor=None, single=None, binary=False):
        self.cursor, self.single, self.binary = cursor, single, binary

    def one(self):
        return self.single

    def keys(self):
        return [entry[0] for entry in self.cursor.description]

    def fetchmany(self, limit):
        records = self.cursor.fetchmany(limit)
        return [(*r[:3], r[3].encode(), *r[4:]) for r in records] if self.binary else records


class Snapshot:
    def __init__(self, engine, conn):
        self.engine, self.conn = engine, conn
        self.dialect = SimpleNamespace(identifier_preparer=SimpleNamespace(quote_identifier=lambda x: f'"{x}"'))

    def exec_driver_sql(self, statement, args=(), execution_options=None):
        sql = statement.strip()
        self.engine.commands.append(sql)
        if sql.startswith("SET TRANSACTION"):
            assert sql == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        elif "pg_get_serial_sequence" in sql:
            return Query(single=(self.engine.watermark, 12 if self.engine.sequence else None))
        elif "pg_catalog.pg_sequence" in sql:
            assert args == (12,)
            return Query(single=("schema", "event_sequence", 1, False))
        elif sql == 'SELECT last_value, is_called FROM "schema"."event_sequence"':
            self.engine.sequence_reads += 1
            last, called = self.engine.sequence
            return Query(single=(last + self.engine.sequence_reads - 1 if self.engine.moving else last, called))
        elif sql.startswith("SELECT * "):
            assert execution_options == {"stream_results": True, "max_row_buffer": 32}
            return Query(self.conn.execute(sql.replace(' COLLATE "C"', " COLLATE BINARY")),
                         binary=" FROM jobs " in sql)
        else:
            raise AssertionError(f"unexpected source operation: {sql}")


class Source:
    def __init__(self, path):
        self.path = path
        self.watermark, self.sequence, self.moving = 40, (50, True), False
        self.commands, self.sequence_reads = [], 0

    @contextmanager
    def begin(self):
        self.sequence_reads = 0
        conn = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        try:
            conn.execute("BEGIN")
            yield Snapshot(self, conn)
        finally:
            conn.close()


class CutoverTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.archive = self.root / "source-fixture.sqlite3"
        self.target = self.root / "fresh.sqlite3"
        self.source = Source(self.archive)
        self.store = Store(self.archive)
        self.payload = dict(schema_version=1, origin_task_id="original", sender="fixture", recipient="a\0b",
                            report_route="same:route", target={"id": "origin"}, content="摘要须稳定")
        self.store.submit_job("a-job", self.payload, _hash(_json(self.payload)))
        self.store.submit_job("Z-job", self.payload, _hash(_json(self.payload)))
        self.first = self.store.publish_result("a-job", "result-v1", "UNKNOWN", {"phase": 1})
        self.store.request_cancel("a-job", "original-cancel")
        self.last = self.store.publish_result("a-job", "result-v2", "REPORTED_COMPLETED", {"phase": 2})
        self.store.ack_result_read("a-job", "original-ack", 2, self.last["result_hash"])

    def test_full_import_and_exact_original_retries(self):
        before = self.archive.read_bytes()
        fingerprint = postgres_fingerprint(self.source)
        self.assertEqual(fingerprint["cursor_high_watermark"], 50)
        self.assertEqual(fingerprint["max_event_cursor"], 6)
        self.assertEqual(fingerprint["cursor_gaps"], 44)
        self.assertEqual(fingerprint["pg_sequence"]["reserved_through"], 50)
        receipt = import_new_sqlite(self.source, self.target)
        self.assertEqual(receipt["source"], fingerprint)
        self.assertEqual(receipt["target"]["core_sha256"], fingerprint["core_sha256"])
        self.assertEqual(self.archive.read_bytes(), before)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(verify_to_sqlite(self.source, self.target)["target"], receipt["target"])

        target = Store(self.target)
        self.assertEqual(target.list_events(recipient="a\0b"), self.store.list_events(recipient="a\0b"))
        self.assertEqual(target.get_job("a-job"), self.store.get_job("a-job"))
        self.assertEqual(target.publish_result("a-job", "result-v2", "REPORTED_COMPLETED", {"phase": 2}), self.last)
        self.assertEqual(target.request_cancel("a-job", "original-cancel")["cursor"], 4)
        self.assertEqual(target.ack_result_read("a-job", "original-ack", 2, self.last["result_hash"])["cursor"], 6)
        self.assertEqual(target.get_job("a-job")["latest_result_version"], 2)
        target.submit_job("next", self.payload, _hash(_json(self.payload)))
        self.assertEqual(target.list_events(cursor=49)["events"][0]["cursor"], 51)

    def test_ledger_high_water_without_sequence_or_before_first_call(self):
        self.source.sequence = None
        self.assertEqual(postgres_fingerprint(self.source)["cursor_high_watermark"], 40)
        self.source.sequence = (100, False)
        self.assertEqual(postgres_fingerprint(self.source)["cursor_high_watermark"], 99)
        self.source.watermark = 5
        with self.assertRaisesRegex(ValueError, "below persisted events"):
            postgres_fingerprint(self.source)

    def test_refuses_moving_sequence_and_never_publishes_partial_target(self):
        self.source.moving = True
        with self.assertRaisesRegex(ValueError, "sequence moved"):
            import_new_sqlite(self.source, self.target)
        self.assertFalse(self.target.exists())

    def test_refuses_existing_target_symlink_and_sidecar(self):
        self.target.write_bytes(b"already exists")
        with self.assertRaises(FileExistsError):
            import_new_sqlite(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), b"already exists")
        self.target.unlink()
        self.target.symlink_to(self.root / "broken")
        with self.assertRaises(FileExistsError):
            import_new_sqlite(self.source, self.target)
        self.target.unlink()
        self.target.with_name(self.target.name + "-wal").touch()
        with self.assertRaises(FileExistsError):
            import_new_sqlite(self.source, self.target)
        self.assertFalse(self.source.commands)

    def test_keeps_absent_target_if_data_exceeds_capacity_or_acks_diverge(self):
        for limits in (dict(max_jobs=1), dict(max_payload_bytes=1)):
            with self.subTest(limits=limits), self.assertRaisesRegex(ValueError, "exceeds configured"):
                import_new_sqlite(self.source, self.target, **limits)
            self.assertFalse(self.target.exists())
        with sqlite3.connect(self.archive) as conn:
            new_data = {"version": 2, "result_hash": "a" * 64}
            conn.execute("UPDATE events SET data_json=?,request_hash=? WHERE event_id='original-ack'",
                         (_json(new_data), _hash(_json({"job_id": "a-job", **new_data}))))
        with self.assertRaisesRegex(ValueError, "acknowledgement"):
            import_new_sqlite(self.source, self.target)
        self.assertFalse(self.target.exists())

    def test_rejects_a_target_exceeding_the_sqlite_page_budget(self):
        payload = dict(self.payload, content="x" * 100000)
        self.store.submit_job("large", payload, _hash(_json(payload)))
        with self.assertRaises(sqlite3.OperationalError):
            import_new_sqlite(self.source, self.target, max_database_bytes=65536)
        self.assertFalse(self.target.exists())

    def test_read_only_target_fingerprint_does_not_create_or_change_files(self):
        with self.assertRaises(FileNotFoundError):
            sqlite_fingerprint(self.target)
        before = self.archive.read_bytes()
        first = sqlite_fingerprint(self.archive)
        self.assertEqual(first, sqlite_fingerprint(self.archive))
        self.assertEqual(before, self.archive.read_bytes())
        self.assertFalse(self.target.exists())
        self.assertFalse(os.path.lexists(str(self.archive) + "-journal"))


@unittest.skipUnless(importlib.util.find_spec("alembic") and importlib.util.find_spec("psycopg"),
                     "requires migration CLI dependencies")
class CutoverCliTest(unittest.TestCase):
    def test_local_fingerprint_never_opens_postgresql(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import json
        from unittest.mock import patch

        from platform_service import migrate

        stdout = StringIO()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mailbox.sqlite3"
            Store(path)
            with (patch("sys.argv", ["migrate", "sqlite-fingerprint", "--target", str(path)]),
                  patch.object(migrate, "configured_engine", side_effect=AssertionError("no PostgreSQL expected")),
                  redirect_stdout(stdout)):
                self.assertEqual(migrate.main(), 0)
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(receipt["backend"], "sqlite")
        self.assertEqual(receipt["cursor_high_watermark"], 0)
