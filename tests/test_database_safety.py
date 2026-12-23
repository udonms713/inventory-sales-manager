"""Startup and lock regressions against disposable, real SQLite databases."""

from contextlib import closing, redirect_stderr
import io
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import app
from tests.legacy_products import seed_legacy_product
from inventory import InventoryStore
import schema


WORKSPACE = Path(__file__).resolve().parents[1]
BUSY_MESSAGE = "DBが使用中です。しばらくしてからもう一度お試しください"


class DatabaseSafetyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-db-safety-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "disposable.sqlite3"

    def connect(self):
        connection = sqlite3.connect(self.database)
        self.addCleanup(connection.close)
        return connection

    def create_current(self):
        store = InventoryStore(self.database)
        try:
            seed_legacy_product(store, "SAFE-001", "安全性確認用商品", 6, 0)
            store.receive("SAFE-001", 1, 0)
        finally:
            store.close()

    def create_legacy(self):
        connection = self.connect()
        with connection:
            connection.execute(schema.PRODUCTS_SQL)
            connection.execute("INSERT INTO products VALUES (?, ?, ?, ?, ?)",
                               ("OLD-001", "旧商品", 6, 2, 17))
        connection.close()

    def snapshot(self):
        uri = self.database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            return (
                connection.execute("PRAGMA user_version").fetchone()[0],
                connection.execute(
                    "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
                ).fetchall(),
                connection.execute("SELECT * FROM products ORDER BY code").fetchall(),
            )

    def update_name_with_revision(self, connection, name):
        business_date, recorded_at = schema.current_timestamps()
        with connection:
            connection.execute("UPDATE products SET name = ? WHERE code = 'SAFE-001'", (name,))
            connection.execute("""
                INSERT INTO product_revisions
                    (product_code, operation, business_date, recorded_at,
                     name, case_size, reorder_point)
                SELECT code, 'update', ?, ?, name, case_size, reorder_point
                FROM products WHERE code = 'SAFE-001'
            """, (business_date, recorded_at))

    def test_current_database_opens_during_another_connections_uncommitted_write(self):
        self.create_current()
        writer = self.connect()
        self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE products SET stock = stock + 1 WHERE code = 'SAFE-001'")
        self.assertTrue(Path(str(self.database) + "-journal").exists())
        with closing(schema.open_database(self.database)) as opened:
            self.assertEqual(opened.execute("PRAGMA user_version").fetchone()[0],
                             schema.SCHEMA_VERSION)
            self.assertEqual(opened.execute("SELECT stock FROM products").fetchone()[0], 6)
        writer.rollback()
        self.assertEqual(writer.execute("SELECT stock FROM products").fetchone()[0], 6)

    def assert_residual_journal_is_allowed(self, mode):
        self.create_current()
        writer = self.connect()
        self.assertEqual(writer.execute(f"PRAGMA journal_mode = {mode}").fetchone()[0],
                         mode.lower())
        self.update_name_with_revision(writer, "更新済み")
        journal = Path(str(self.database) + "-journal")
        self.assertTrue(journal.exists())
        if mode == "TRUNCATE":
            self.assertEqual(journal.stat().st_size, 0)
        else:
            self.assertGreater(journal.stat().st_size, 0)
        with closing(schema.open_database(self.database)) as opened:
            self.assertEqual(opened.execute("SELECT name FROM products").fetchone()[0],
                             "更新済み")
        self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone()[0], mode.lower())

    def test_persist_journal_remaining_after_commit_does_not_reject_startup(self):
        self.assert_residual_journal_is_allowed("PERSIST")

    def test_truncated_journal_remaining_after_commit_does_not_reject_startup(self):
        self.assert_residual_journal_is_allowed("TRUNCATE")

    def test_current_wal_database_opens_with_a_live_wal_and_keeps_wal_mode(self):
        self.create_current()
        writer = self.connect()
        self.assertEqual(writer.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
        self.update_name_with_revision(writer, "WAL商品")
        self.assertTrue(Path(str(self.database) + "-wal").exists())
        with closing(schema.open_database(self.database)) as opened:
            self.assertEqual(opened.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(opened.execute("SELECT name FROM products").fetchone()[0], "WAL商品")
        self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_current_wal_database_opens_after_last_writer_has_closed(self):
        self.create_current()
        writer = self.connect()
        self.assertEqual(writer.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
        writer.close()
        self.assertEqual(self.database.read_bytes()[18:20], b"\x02\x02")
        with closing(schema.open_database(self.database)) as opened:
            self.assertEqual(opened.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(opened.execute("SELECT stock FROM products").fetchone()[0], 6)

    def test_exclusive_lock_times_out_as_busy_instead_of_migration_or_corruption(self):
        self.create_current()
        writer = self.connect()
        writer.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        with patch("schema.BUSY_TIMEOUT_MS", 80):
            with self.assertRaises(schema.DatabaseBusyError) as raised:
                schema.open_database(self.database)
        self.assertGreaterEqual(time.monotonic() - started, 0.04)
        self.assertEqual(str(raised.exception), BUSY_MESSAGE)
        self.assertNotIsInstance(raised.exception, schema.MigrationRequiredError)
        self.assertNotIsInstance(raised.exception, schema.DatabaseCorruptError)
        writer.rollback()
        with closing(schema.open_database(self.database)) as opened:
            self.assertEqual(opened.execute("SELECT stock FROM products").fetchone()[0], 6)

    def test_application_displays_busy_message_for_a_real_database_lock(self):
        self.create_current()
        writer = self.connect()
        writer.execute("BEGIN EXCLUSIVE")
        stderr = io.StringIO()
        with patch("schema.BUSY_TIMEOUT_MS", 80), patch("app.InventoryApp") as gui, \
                redirect_stderr(stderr):
            with patch("app.prepare_database", return_value=self.database):
                self.assertEqual(app.main([]), 1)
        gui.assert_not_called()
        self.assertIn(BUSY_MESSAGE, stderr.getvalue())
        self.assertNotIn("DBの移行が必要", stderr.getvalue())
        self.assertNotIn("破損", stderr.getvalue())
        writer.rollback()

    def test_stock_write_lock_timeout_is_displayed_as_busy_without_partial_updates(self):
        self.create_current()
        with patch("schema.BUSY_TIMEOUT_MS", 80):
            store = InventoryStore(self.database)
        self.addCleanup(store.close)
        writer = self.connect()
        writer.execute("BEGIN IMMEDIATE")
        with self.assertRaises(sqlite3.OperationalError) as raised:
            store.receive("SAFE-001", 0, 1)
        # Exercise the actual error formatter without creating a Tk window.
        view = SimpleNamespace(status_var=Mock())
        with patch("app.messagebox.showerror") as showerror:
            app.InventoryApp._show_error(view, raised.exception)
        showerror.assert_called_once()
        message = showerror.call_args.args[1]
        self.assertIn(BUSY_MESSAGE, message)
        self.assertNotIn("DBの移行が必要", message)
        self.assertNotIn("破損", message)
        self.assertIn(BUSY_MESSAGE, view.status_var.set.call_args.args[0])
        writer.rollback()
        self.assertEqual(store.get_product("SAFE-001").stock, 6)
        self.assertEqual(store._connection.execute(
            "SELECT COUNT(*), SUM(quantity_delta) FROM stock_movements"
        ).fetchone()[:], (1, 6))

    def test_legacy_startup_preserves_data_schema_version_and_file_bytes(self):
        self.create_legacy()
        before = self.snapshot()
        before_bytes = self.database.read_bytes()
        before_files = set(self.directory.iterdir())
        with self.assertRaises(schema.MigrationRequiredError):
            schema.open_database(self.database)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)
        self.assertEqual(set(self.directory.iterdir()), before_files)

    def test_legacy_wal_startup_preserves_committed_data_and_schema(self):
        self.create_legacy()
        writer = self.connect()
        self.assertEqual(writer.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
        with writer:
            writer.execute("UPDATE products SET stock = 19 WHERE code = 'OLD-001'")
        before = self.snapshot()
        before_bytes = self.database.read_bytes()
        wal = Path(str(self.database) + "-wal")
        before_wal = wal.read_bytes()
        with self.assertRaises(schema.MigrationRequiredError):
            schema.open_database(self.database)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)
        self.assertEqual(wal.read_bytes(), before_wal)
        self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_unsupported_version_is_rejected_without_changing_the_database(self):
        self.create_legacy()
        writer = self.connect()
        with writer:
            writer.execute("PRAGMA user_version = 99")
        before = self.snapshot()
        before_bytes = self.database.read_bytes()
        with self.assertRaises(schema.UnsupportedSchemaError):
            schema.open_database(self.database)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)

    def test_invalid_database_bytes_are_distinguished_from_busy_and_migration(self):
        self.database.write_bytes(b"this disposable file is not a SQLite database\n" * 20)
        before_bytes = self.database.read_bytes()
        with self.assertRaises(schema.DatabaseCorruptError) as raised:
            schema.open_database(self.database)
        self.assertNotIsInstance(raised.exception, schema.DatabaseBusyError)
        self.assertNotIsInstance(raised.exception, schema.MigrationRequiredError)
        self.assertEqual(self.database.read_bytes(), before_bytes)

    def test_migration_write_lock_timeout_leaves_source_and_backup_path_untouched(self):
        self.create_legacy()
        before = self.snapshot()
        before_bytes = self.database.read_bytes()
        writer = self.connect()
        writer.execute("BEGIN IMMEDIATE")
        self.assertFalse(Path(str(self.database) + "-journal").exists())
        backup = self.directory / "uncreated-backup.sqlite3"
        started = time.monotonic()
        with patch("schema.BUSY_TIMEOUT_MS", 80):
            with self.assertRaises(schema.DatabaseBusyError) as raised:
                schema.migrate_database(self.database, backup)
        self.assertGreaterEqual(time.monotonic() - started, 0.04)
        self.assertEqual(str(raised.exception), BUSY_MESSAGE)
        self.assertFalse(backup.exists())
        self.assertEqual(self.database.read_bytes(), before_bytes)
        writer.rollback()
        self.assertEqual(self.snapshot(), before)

    def test_migration_waits_for_active_writer_with_a_real_journal_then_aborts(self):
        self.create_legacy()
        before = self.snapshot()
        writer = self.connect()
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE products SET stock = 19 WHERE code = 'OLD-001'")
        journal = Path(str(self.database) + "-journal")
        self.assertTrue(journal.exists())
        before_bytes = self.database.read_bytes()
        before_journal = journal.read_bytes()
        backup = self.directory / "uncreated-active-writer-backup.sqlite3"
        started = time.monotonic()
        with patch("schema.BUSY_TIMEOUT_MS", 80):
            with self.assertRaises(schema.DatabaseBusyError) as raised:
                schema.migrate_database(self.database, backup)
        self.assertGreaterEqual(time.monotonic() - started, 0.04)
        self.assertEqual(str(raised.exception), BUSY_MESSAGE)
        self.assertFalse(backup.exists())
        self.assertTrue(writer.in_transaction)
        self.assertEqual(writer.execute("SELECT stock FROM products").fetchone()[0], 19)
        self.assertEqual(writer.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual(self.database.read_bytes(), before_bytes)
        self.assertEqual(journal.read_bytes(), before_journal)
        self.assertEqual(self.snapshot(), before)
        writer.rollback()
        self.assertEqual(self.snapshot(), before)

    def test_backup_lock_acquired_after_probe_still_has_a_bounded_busy_timeout(self):
        self.create_legacy()
        before = self.snapshot()
        before_bytes = self.database.read_bytes()
        blocker = self.connect()
        backup = self.directory / "interrupted-backup.sqlite3"
        real_connect = schema._connect
        lock_acquisitions = []

        def connect_then_lock_source(path, mode):
            connection = real_connect(path, mode)
            if Path(path).resolve() == backup.resolve() and mode == "rw":
                # The initial write-lock probe already succeeded. Acquire a
                # real lock immediately before SQLite's Backup API starts.
                blocker.execute("BEGIN EXCLUSIVE")
                lock_acquisitions.append(True)
            return connection

        started = time.monotonic()
        try:
            with patch("schema.BUSY_TIMEOUT_MS", 80), \
                    patch("schema._connect", side_effect=connect_then_lock_source):
                with self.assertRaises(schema.DatabaseBusyError) as raised:
                    schema.migrate_database(self.database, backup)
            elapsed = time.monotonic() - started
            self.assertEqual(lock_acquisitions, [True])
            self.assertGreaterEqual(elapsed, 0.04)
            self.assertLess(elapsed, 2)
            self.assertEqual(str(raised.exception), BUSY_MESSAGE)
            self.assertEqual(self.database.read_bytes(), before_bytes)
            # A newly created backup may remain, but has not been verified.
        finally:
            blocker.rollback()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)

    def test_legacy_hot_journal_needing_recovery_is_refused_without_writes(self):
        self.create_legacy()
        connection = self.connect()
        with connection:
            connection.executemany(
                "INSERT INTO products VALUES (?, ?, 6, 0, 0)",
                ((f"CRASH-{index:04d}", "x" * 1000) for index in range(2000)),
            )
        connection.close()
        # Only this newly created child process is involved. SQLite creates and
        # writes the journal; no test code edits or deletes any sidecar.
        child = """
import os
import sqlite3
import sys
connection = sqlite3.connect(sys.argv[1])
connection.execute('PRAGMA cache_size = 1')
connection.execute('BEGIN IMMEDIATE')
connection.execute("UPDATE products SET name = 'changed:' || name")
os._exit(0)
"""
        subprocess.run([sys.executable, "-B", "-c", child, str(self.database)],
                       cwd=WORKSPACE, check=True, timeout=20, capture_output=True)
        journal = Path(str(self.database) + "-journal")
        self.assertTrue(journal.exists())
        before_bytes = self.database.read_bytes()
        before_journal = journal.read_bytes()
        self.assertEqual(before_journal[:8], b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7")
        before_files = set(self.directory.iterdir())
        with self.assertRaises(schema.DatabaseRecoveryError) as raised:
            schema.open_database(self.database)
        self.assertNotIsInstance(raised.exception, schema.MigrationRequiredError)
        self.assertNotIsInstance(raised.exception, schema.DatabaseCorruptError)
        self.assertEqual(self.database.read_bytes(), before_bytes)
        self.assertEqual(journal.read_bytes(), before_journal)
        self.assertEqual(set(self.directory.iterdir()), before_files)


if __name__ == "__main__":
    unittest.main()
