"""Schema and migration checks, exclusively on temporary SQLite files."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import schema


WORKSPACE = Path(__file__).resolve().parents[1]
LEGACY_SQL = """
    CREATE TABLE products (
        code TEXT PRIMARY KEY NOT NULL CHECK(length(trim(code)) > 0),
        name TEXT NOT NULL CHECK(length(trim(name)) > 0),
        case_size INTEGER NOT NULL
            CHECK(typeof(case_size) = 'integer' AND case_size >= 1),
        reorder_point INTEGER NOT NULL
            CHECK(typeof(reorder_point) = 'integer' AND reorder_point >= 0),
        stock INTEGER NOT NULL DEFAULT 0
            CHECK(typeof(stock) = 'integer' AND stock >= 0)
    )
"""
PRODUCTS = [("CLIP-0", "紙テープ", 24, 3, 0),
            ("NOTE-1", "手帳小 '限定'", 6, 5, 17),
            ("TAPE-2", "赤ペン細", 12, 0, 8)]


class MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-migration-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "legacy.sqlite3"
        self.backup = self.directory / "before-history.sqlite3"

    def connect(self, path=None):
        connection = sqlite3.connect(path or self.database)
        connection.execute("PRAGMA foreign_keys = ON")
        self.addCleanup(connection.close)
        return connection

    def create_legacy(self, products=PRODUCTS):
        connection = self.connect()
        with connection:
            connection.execute(LEGACY_SQL)
            connection.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?)", products)
        connection.close()

    def snapshot(self, path=None):
        connection = self.connect(path)
        result = (connection.execute("PRAGMA user_version").fetchone()[0],
                  connection.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall(),
                  connection.execute("SELECT * FROM products ORDER BY code").fetchall())
        connection.close()
        return result

    def test_migration_preserves_every_product_and_creates_opening_even_at_zero(self):
        self.create_legacy()
        before = self.snapshot()
        schema.migrate_database(self.database, self.backup)
        connection = schema.open_database(self.database)
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], schema.SCHEMA_VERSION)
        self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM products ORDER BY code")],
                         sorted(PRODUCTS))
        self.assertEqual([tuple(row) for row in connection.execute("""
            SELECT product_code, operation, name, case_size, reorder_point
            FROM product_revisions ORDER BY product_code
        """)], [(code, "migration", name, case_size, reorder_point)
                for code, name, case_size, reorder_point, _ in sorted(PRODUCTS)])
        self.assertEqual([tuple(row) for row in connection.execute("""
            SELECT product_code, kind, quantity_delta FROM stock_movements ORDER BY product_code
        """)], [(row[0], "opening", row[4]) for row in sorted(PRODUCTS)])
        self.assertEqual(connection.execute("""
            SELECT COUNT(*) FROM products p WHERE p.stock != (
                SELECT COALESCE(SUM(quantity_delta), 0) FROM stock_movements m
                WHERE m.product_code = p.code)
        """).fetchone()[0], 0)
        self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.snapshot(self.backup), before)
        self.assertEqual(self.connect(self.backup).execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_empty_legacy_products_is_migrated_without_inventing_products(self):
        self.create_legacy([])
        schema.migrate_database(self.database, self.backup)
        connection = schema.open_database(self.database)
        self.addCleanup(connection.close)
        for table in ("products", "product_revisions", "stock_movements"):
            self.assertEqual(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_opening_is_unique_per_product_in_database(self):
        self.create_legacy()
        schema.migrate_database(self.database, self.backup)
        connection = self.connect()
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("""
                INSERT INTO stock_movements
                    (product_code, product_revision_id, kind, quantity_delta, business_date, recorded_at)
                SELECT product_code, product_revision_id, kind, quantity_delta, business_date, recorded_at
                FROM stock_movements WHERE product_code = 'CLIP-0'
            """)
        connection.rollback()
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM stock_movements").fetchone()[0], 3)

    def test_second_migration_is_rejected_without_creating_another_backup(self):
        self.create_legacy()
        schema.migrate_database(self.database, self.backup)
        before = self.snapshot()
        other_backup = self.directory / "second.sqlite3"
        with self.assertRaisesRegex(schema.SchemaError, "移行済み"):
            schema.migrate_database(self.database, other_backup)
        self.assertFalse(other_backup.exists())
        self.assertEqual(self.snapshot(), before)

    def test_failure_after_first_ddl_rolls_back_all_schema_changes(self):
        self.create_legacy()
        before = self.snapshot()

        def fail_midway(connection):
            connection.execute("CREATE TABLE product_revisions (id INTEGER PRIMARY KEY AUTOINCREMENT)")
            raise sqlite3.OperationalError("injected DDL failure")

        with patch("schema._create_history_tables", side_effect=fail_midway):
            with self.assertRaisesRegex(sqlite3.OperationalError, "injected DDL failure"):
                schema.migrate_database(self.database, self.backup)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot(self.backup), before)

    def test_history_insert_failure_rolls_back_ddl_data_and_version(self):
        self.create_legacy()
        before = self.snapshot()
        create = schema._create_history_tables

        def fail_insertion(connection):
            create(connection)
            connection.execute("""
                CREATE TRIGGER reject_opening BEFORE INSERT ON stock_movements
                BEGIN SELECT RAISE(ABORT, 'injected opening failure'); END
            """)

        with patch("schema._create_history_tables", side_effect=fail_insertion):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected opening failure"):
                schema.migrate_database(self.database, self.backup)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot(self.backup), before)

    def test_post_migration_verification_failure_rolls_back(self):
        self.create_legacy()
        before = self.snapshot()
        check = schema._integrity_check
        calls = []

        def fail_source_check(connection):
            calls.append(connection)
            check(connection)
            if len(calls) == 2:
                raise schema.SchemaError("injected final verification failure")

        with patch("schema._integrity_check", side_effect=fail_source_check):
            with self.assertRaisesRegex(schema.SchemaError, "final verification"):
                schema.migrate_database(self.database, self.backup)
        self.assertEqual(self.snapshot(), before)

    def test_backup_verification_failure_never_changes_source(self):
        self.create_legacy()
        before = self.snapshot()
        original_bytes = self.database.read_bytes()
        with patch("schema._integrity_check", side_effect=schema.SchemaError("bad backup")):
            with self.assertRaisesRegex(schema.SchemaError, "bad backup"):
                schema.migrate_database(self.database, self.backup)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database.read_bytes(), original_bytes)

    def test_changes_between_backup_and_write_lock_abort_migration(self):
        self.create_legacy()
        check = schema._integrity_check

        def change_source_after_backup(connection):
            check(connection)
            other = self.connect()
            with other:
                other.execute("UPDATE products SET stock = 9 WHERE code = 'TAPE-2'")
            other.close()

        with patch("schema._integrity_check", side_effect=change_source_after_backup):
            with self.assertRaisesRegex(schema.SchemaError, "バックアップ後"):
                schema.migrate_database(self.database, self.backup)
        connection = self.connect()
        self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual(connection.execute("SELECT stock FROM products WHERE code = 'TAPE-2'").fetchone()[0], 9)
        self.assertEqual(connection.execute("SELECT name FROM sqlite_master WHERE name = 'stock_movements'").fetchall(), [])
        self.assertEqual(self.connect(self.backup).execute(
            "SELECT stock FROM products WHERE code = 'TAPE-2'").fetchone()[0], 8)

    def test_legacy_normal_open_is_rejected_without_any_file_change(self):
        for name, rows in (("populated", PRODUCTS), ("empty", [])):
            with self.subTest(name=name):
                self.database = self.directory / f"{name}.sqlite3"
                self.create_legacy(rows)
                before = self.snapshot()
                before_bytes = self.database.read_bytes()
                before_files = set(self.directory.iterdir())
                with self.assertRaisesRegex(schema.MigrationRequiredError, "DBの移行が必要です"):
                    schema.open_database(self.database)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.database.read_bytes(), before_bytes)
                self.assertEqual(set(self.directory.iterdir()), before_files)

    def test_unsupported_version_is_rejected_by_open_and_migration(self):
        self.create_legacy()
        connection = self.connect()
        with connection:
            connection.execute("PRAGMA user_version = 99")
        connection.close()
        before = self.snapshot()
        before_bytes = self.database.read_bytes()
        for operation in (lambda: schema.open_database(self.database),
                          lambda: schema.migrate_database(self.database, self.backup)):
            with self.subTest(operation=operation):
                with self.assertRaises(schema.UnsupportedSchemaError):
                    operation()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)
        self.assertFalse(self.backup.exists())

    def test_missing_and_existing_empty_files_initialize_latest_schema(self):
        for filename, precreate in (("new.sqlite3", False), ("blank.sqlite3", True)):
            with self.subTest(filename=filename):
                path = self.directory / filename
                if precreate:
                    path.touch()
                connection = schema.open_database(path)
                try:
                    self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], schema.SCHEMA_VERSION)
                    self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                    self.assertEqual({row[0] for row in connection.execute("""
                        SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT GLOB 'sqlite_*'
                    """)}, {"products", "product_revisions", "stock_movements"})
                finally:
                    connection.close()

    def test_nonempty_unrecognized_schema_is_never_initialized(self):
        connection = self.connect()
        with connection:
            connection.execute("CREATE TABLE unrelated (id INTEGER)")
        connection.close()
        before = self.database.read_bytes()
        with self.assertRaises(schema.SchemaError):
            schema.open_database(self.database)
        self.assertEqual(self.database.read_bytes(), before)

    def test_current_version_without_history_is_rejected_unchanged(self):
        self.create_legacy()
        connection = self.connect()
        with connection:
            connection.execute(f"PRAGMA user_version = {schema.SCHEMA_VERSION}")
        connection.close()
        before = self.snapshot()
        before_bytes = self.database.read_bytes()
        with self.assertRaises(schema.SchemaError):
            schema.open_database(self.database)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)

    def test_sqlitex_named_user_table_is_not_mistaken_for_internal_or_empty(self):
        connection = self.connect()
        with connection:
            connection.execute("CREATE TABLE sqlitex_custom (id INTEGER)")
        connection.close()
        before = self.database.read_bytes()
        with self.assertRaises(schema.SchemaError):
            schema.open_database(self.database)
        self.assertEqual(self.database.read_bytes(), before)

    def test_existing_backup_and_same_source_destination_are_rejected(self):
        self.create_legacy()
        before = self.snapshot()
        self.backup.write_bytes(b"do not overwrite")
        with self.assertRaises(FileExistsError):
            schema.migrate_database(self.database, self.backup)
        self.assertEqual(self.backup.read_bytes(), b"do not overwrite")
        with self.assertRaises(schema.SchemaError):
            schema.migrate_database(self.database, self.database)
        self.assertEqual(self.snapshot(), before)

    def test_migration_of_missing_source_does_not_create_a_database(self):
        with self.assertRaises(sqlite3.OperationalError):
            schema.migrate_database(self.database, self.backup)
        self.assertFalse(self.database.exists())
        self.assertFalse(self.backup.exists())

    def test_large_stocks_are_checked_without_total_integer_overflow(self):
        large = 2**63 - 1
        products = [("A", "商品A", 1, 0, large), ("B", "商品B", 1, 0, large)]
        self.create_legacy(products)
        schema.migrate_database(self.database, self.backup)
        self.assertEqual(self.snapshot()[2], products)
        self.assertEqual(self.connect().execute("SELECT quantity_delta FROM stock_movements ORDER BY product_code").fetchall(),
                         [(large,), (large,)])

    def test_timestamps_share_an_instant_and_use_japan_business_date(self):
        instant = datetime(2026, 10, 28, 16, 30, 0, 123456, tzinfo=timezone.utc)
        with patch("schema.datetime") as clock:
            clock.now.return_value = instant
            business_date, recorded_at = schema.current_timestamps()
        self.assertEqual(business_date, "2026-10-29")
        self.assertEqual(recorded_at, "2026-10-28T16:30:00.123456Z")

    def test_external_replace_cannot_overwrite_history_without_recursive_triggers(self):
        self.create_legacy()
        schema.migrate_database(self.database, self.backup)
        connection = self.connect()
        self.assertEqual(connection.execute("PRAGMA recursive_triggers").fetchone()[0], 0)
        for table in ("product_revisions", "stock_movements"):
            with self.subTest(table=table):
                before = connection.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
                columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
                values = list(before[0])
                values[columns.index("recorded_at")] = "2000-01-01T00:00:00Z"
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(f"INSERT OR REPLACE INTO {table} VALUES ({','.join('?' for _ in values)})", values)
                connection.rollback()
                self.assertEqual(connection.execute(f"SELECT * FROM {table} ORDER BY id").fetchall(), before)
        before = connection.execute("SELECT * FROM stock_movements ORDER BY id").fetchall()
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("""
                INSERT OR REPLACE INTO stock_movements
                    (product_code, product_revision_id, kind, quantity_delta, business_date, recorded_at)
                SELECT product_code, product_revision_id, kind, quantity_delta, business_date, recorded_at
                FROM stock_movements WHERE product_code = 'CLIP-0'
            """)
        connection.rollback()
        self.assertEqual(connection.execute("SELECT * FROM stock_movements ORDER BY id").fetchall(), before)

    def test_legacy_wal_startup_stays_read_only_and_migration_rejects_wal(self):
        for active in (False, True):
            with self.subTest(active_connection=active):
                self.database = self.directory / f"wal-{active}.sqlite3"
                self.backup = self.directory / f"wal-backup-{active}.sqlite3"
                self.create_legacy()
                connection = self.connect()
                self.assertEqual(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
                with connection:
                    connection.execute("UPDATE products SET stock = 18 WHERE code = 'NOTE-1'")
                if not active:
                    connection.close()
                    self.assertFalse(Path(str(self.database) + "-wal").exists())
                    self.assertEqual(self.database.read_bytes()[18:20], b"\x02\x02")
                before = self.database.read_bytes()
                wal = Path(str(self.database) + "-wal")
                before_wal = wal.read_bytes() if wal.exists() else None
                with self.assertRaisesRegex(schema.MigrationRequiredError, "DBの移行が必要です"):
                    schema.open_database(self.database)
                self.assertEqual(self.database.read_bytes(), before)
                if before_wal is not None:
                    self.assertEqual(wal.read_bytes(), before_wal)
                with patch("schema._connect", side_effect=AssertionError("must not connect")):
                    with self.assertRaisesRegex(schema.MigrationRequiredError, "状態を整備"):
                        schema.migrate_database(self.database, self.backup)
                self.assertEqual(self.database.read_bytes(), before)
                self.assertFalse(self.backup.exists())
                connection.close()

    def test_legacy_persist_journal_is_not_manually_removed_by_startup_or_migration(self):
        self.create_legacy()
        connection = self.connect()
        self.assertEqual(connection.execute("PRAGMA journal_mode = PERSIST").fetchone()[0], "persist")
        with connection:
            connection.execute("UPDATE products SET stock = 18 WHERE code = 'NOTE-1'")
        sidecar = Path(str(self.database) + "-journal")
        self.assertTrue(sidecar.exists())
        before_files = {path.name: path.read_bytes() for path in self.directory.iterdir()}
        for operation in (lambda: schema.open_database(self.database),
                          lambda: schema.migrate_database(self.database, self.backup)):
            with self.assertRaises(schema.MigrationRequiredError):
                operation()
            self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, before_files)
        self.assertFalse(self.backup.exists())


if __name__ == "__main__":
    unittest.main()
