"""Migration acceptance using only new, disposable databases and backups."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import backup
from inventory import InitialProduct, InventoryStore
import migrate_v1_to_v2 as migration
from restore_backup import RestoreError, restore_database
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class V1ToV2MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-v1-to-v2-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "v1.sqlite3"
        self.saved = self.directory / "before-v2.sqlite3"

    def create_v1(self, path):
        with closing(InventoryStore(path)) as store:
            store.import_products([InitialProduct(2, "A", "ノート", 6, 2, 12),
                                   InitialProduct(3, "B", "赤ペン", 12, 1, 0)])

    def receipt(self, path, supplier=None, amount=None, *, code="A",
                date="2022-04-02", recorded_at="2025-11-06T10:11:12.123456Z"):
        # v1 stores these columns but its current public API has no parameters
        # for them. Seed a movement with the stock update in the same transaction.
        with closing(schema._connect(path, "rw")) as connection, connection:
            connection.execute("UPDATE products SET stock = stock + 1 WHERE code = ?", (code,))
            cursor = connection.execute("""
                INSERT INTO stock_movements (
                    product_code, product_revision_id, kind, quantity_delta, business_date, recorded_at,
                    receive_cases, receive_bottles, case_size_at_receipt, supplier, purchase_total_yen)
                SELECT ?, id, 'receipt', 1, ?, ?, 0, 1, case_size, ?, ?
                FROM product_revisions WHERE product_code = ? ORDER BY id DESC LIMIT 1
            """, (code, date, recorded_at, supplier, amount, code))
            return cursor.lastrowid

    def rows(self, path, sql):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
            return connection.execute(sql).fetchall()

    def migrate(self):
        migration.migrate_v1_to_v2(self.database, self.saved)

    def test_every_receipt_is_seeded_and_all_existing_objects_and_rows_survive(self):
        self.create_v1(self.database)
        values = [(None, None, "A"), ("A商店", None, "B"), (None, 0, "A"),
                  ("A商店", 9_999_999, "A"), ("a商店", 0, "B"), ("紙" * 100, 23, "A")]
        ids = [self.receipt(self.database, name, amount, code=code, date=f"2024-08-0{index}")
               for index, (name, amount, code) in enumerate(values, 1)]
        with closing(InventoryStore(self.database)) as store:
            store.update_product("B", "新赤ペン", 24, 3)
            store.ship("A", 2)
            shipment = store.list_stock_history(kind="shipment").items[0]
            store.cancel_receipt(ids[1])
            store.cancel_shipment(shipment.id)
            store.adjust_stock("A", -3, "OTHER")
        with closing(schema._connect(self.database, "rw")) as connection, connection:
            connection.execute("UPDATE sqlite_sequence SET seq = seq + 50")
            connection.execute("PRAGMA application_id = 123456")
            connection.execute("ANALYZE")
        queries = (
            "SELECT rowid, * FROM products ORDER BY rowid",
            "SELECT * FROM product_revisions ORDER BY id",
            "SELECT * FROM stock_movements ORDER BY id",
            "SELECT rowid, * FROM sqlite_sequence WHERE name != 'suppliers' ORDER BY rowid",
            "SELECT * FROM sqlite_stat1 ORDER BY rowid",
            "SELECT * FROM sqlite_master ORDER BY type, name",
            "PRAGMA application_id",
        )
        before = [self.rows(self.database, query) for query in queries]
        expected_v1 = backup.validate_database(self.database)
        self.migrate()
        self.assertEqual(backup.validate_database(self.saved), expected_v1)
        for query, expected in zip(queries, before):
            with self.subTest(query=query):
                self.assertEqual(self.rows(self.saved, query), expected)
                actual = self.rows(self.database, query)
                if "sqlite_master" in query:
                    self.assertTrue(set(expected).issubset(actual))
                else:
                    self.assertEqual(actual, expected)

        self.assertEqual(self.rows(self.database, """
            SELECT receipt_movement_id, revision_no, s.name, supplier_name_snapshot,
                   purchase_total_yen, reason, business_date, recorded_at
            FROM receipt_procurement_revisions r LEFT JOIN suppliers s ON r.supplier_id = s.id
            ORDER BY receipt_movement_id
        """), [(receipt_id, 0, name, name, amount, None, f"2024-08-0{index}",
                "2025-11-06T10:11:12.123456Z")
               for index, (receipt_id, (name, amount, _)) in enumerate(zip(ids, values), 1)])
        self.assertEqual(self.rows(self.database, "SELECT name, is_active FROM suppliers ORDER BY name"),
                         [("A商店", 1), ("a商店", 1), ("紙" * 100, 1)])
        self.assertEqual(self.rows(self.database, """
            SELECT count(*), count(DISTINCT supplier_id) FROM receipt_procurement_revisions
            WHERE supplier_name_snapshot = 'A商店'
        """), [(2, 1)])

        fresh = self.directory / "new-v2.sqlite3"
        schema.create_v2_database(fresh)
        with closing(schema._connect(self.database, "rw")) as migrated, \
                closing(schema._connect(fresh, "ro")) as new:
            self.assertEqual(schema.validate_schema(migrated), 2)
            self.assertEqual(schema._objects(migrated), schema._objects(new))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "cancelled receipt cannot be revised"):
                with migrated:
                    migrated.execute("""
                        INSERT INTO receipt_procurement_revisions
                            (receipt_movement_id, revision_no, business_date, recorded_at)
                        VALUES (?, 1, '2024-08-03', '2025-11-06T10:11:12Z')
                    """, (ids[1],))

    def test_empty_v1_migrates_without_inventing_rows(self):
        schema.open_database(self.database).close()
        self.migrate()
        self.assertEqual(self.rows(self.database, "PRAGMA user_version"), [(2,)])
        self.assertEqual(self.rows(self.database, "SELECT * FROM suppliers"), [])
        self.assertEqual(self.rows(self.database, "SELECT * FROM receipt_procurement_revisions"), [])
        self.assertEqual(backup.validate_database(self.saved)["version"], 1)

    def test_invalid_receipt_data_is_rejected_with_id_and_field_without_changes(self):
        cases = (
            ("supplier", "", "仕入先名"), ("supplier", " 仕入先", "仕入先名"),
            ("supplier", "仕入先\u3000", "仕入先名"), ("supplier", "紙" * 101, "仕入先名"),
            ("supplier", "仕入\0先", "仕入先名"), ("supplier", b"supplier", "仕入先名"),
            ("purchase_total_yen", 10_000_000, "仕入金額"), ("purchase_total_yen", -1, "仕入金額"),
            ("purchase_total_yen", 1.5, "仕入金額"), ("business_date", "", "業務日付"),
            ("recorded_at", b"date", "記録日時"), ("id", 0, "正の整数"),
        )
        for index, (field, value, message) in enumerate(cases):
            with self.subTest(field=field, case=index):
                path = self.directory / f"invalid-{index}.sqlite3"
                self.create_v1(path)
                # Only the fixture bypasses SQLite checks so it can represent
                # previously persisted invalid data, including negative prices.
                with closing(schema._connect(path, "rw")) as connection, connection:
                    connection.execute("PRAGMA ignore_check_constraints = ON")
                    connection.execute("""
                        INSERT INTO stock_movements
                            (id, product_code, product_revision_id, kind, quantity_delta, business_date,
                             recorded_at, receive_cases, receive_bottles, case_size_at_receipt,
                             supplier, purchase_total_yen)
                        SELECT :id, product_code, id, 'receipt', 1, :business_date, :recorded_at,
                               0, 1, case_size, :supplier, :purchase_total_yen
                        FROM product_revisions WHERE product_code = 'A'
                    """, dict(id=80, business_date="2025-11-06", recorded_at="2025-11-06T00:00:00Z",
                              supplier=None, purchase_total_yen=None) | {field: value})
                    connection.execute("UPDATE products SET stock = stock + 1 WHERE code = 'A'")
                receipt_id = value if field == "id" else 80
                before = path.read_bytes()
                with self.assertRaisesRegex(schema.SchemaError, f"入荷ID {receipt_id}.*{message}"):
                    migration.migrate_v1_to_v2(path, self.saved)
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse(self.saved.exists())

    def test_bad_foreign_key_is_rejected(self):
        self.create_v1(self.database)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            cursor = connection.execute("""
                INSERT INTO stock_movements
                    (product_code, product_revision_id, kind, quantity_delta, business_date, recorded_at,
                     receive_cases, receive_bottles, case_size_at_receipt)
                VALUES ('A', 999, 'receipt', 1, '2025-11-06', '2025-11-06T00:00:00Z', 0, 1, 6)
            """)
            receipt_id = cursor.lastrowid
        before = self.database.read_bytes()
        with self.assertRaisesRegex(schema.SchemaError, f"行ID {receipt_id}.*外部キー"):
            self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.saved.exists())

    def test_bad_reversal_is_rejected_even_if_foreign_keys_and_totals_match(self):
        self.create_v1(self.database)
        receipt_id = self.receipt(self.database)
        with closing(schema._connect(self.database, "rw")) as connection, connection:
            connection.execute("UPDATE products SET stock = stock - 2 WHERE code = 'A'")
            connection.execute("""
                INSERT INTO stock_movements
                    (product_code, product_revision_id, kind, quantity_delta, business_date,
                     recorded_at, reversal_of_id)
                SELECT product_code, product_revision_id, 'reversal', -2, business_date, recorded_at, id
                FROM stock_movements WHERE id = ?
            """, (receipt_id,))
        before = self.database.read_bytes()
        self.assertEqual(backup.validate_database(self.database)["version"], 1)
        with self.assertRaisesRegex(schema.SchemaError, f"取消元の入荷ID {receipt_id}.*不正"):
            self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.saved.exists())

    def test_bad_stock_is_rejected_before_backup_publication(self):
        self.create_v1(self.database)
        with closing(schema._connect(self.database, "rw")) as connection, connection:
            connection.execute("UPDATE products SET stock = stock + 1 WHERE code = 'A'")
        before = self.database.read_bytes()
        with self.assertRaisesRegex(schema.SchemaError, "在庫履歴合計"):
            self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.saved.exists())

    def test_existing_backup_and_its_sidecars_are_protected(self):
        self.create_v1(self.database)
        before = self.database.read_bytes()
        for suffix in ("", "-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                occupied = Path(str(self.saved) + suffix)
                occupied.write_bytes(b"keep existing file")
                try:
                    with self.assertRaises(RestoreError):
                        self.migrate()
                    self.assertEqual(occupied.read_bytes(), b"keep existing file")
                    self.assertEqual(self.database.read_bytes(), before)
                finally:
                    occupied.unlink()

    def test_failed_backup_verification_stops_before_migration(self):
        self.create_v1(self.database)
        before = self.database.read_bytes()
        with patch("backup.validate_database", side_effect=schema.SchemaError("backup check failed")):
            with self.assertRaisesRegex(backup.BackupValidationError, "backup check failed"):
                self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.saved.exists())

    def test_other_writer_cannot_change_source_after_verified_backup(self):
        self.create_v1(self.database)
        self.receipt(self.database)
        expected = backup.validate_database(self.database)
        with closing(sqlite3.connect(self.database, timeout=0)) as writer:
            def assert_write_blocked():
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    writer.execute("UPDATE products SET stock = stock + 1 WHERE code = 'A'")
                self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                writer.rollback()

            def check_during_copy(connection, path):
                assert_write_blocked()
                return copy_snapshot(connection, path)

            def check_after_copy(connection):
                self.assertEqual(backup.validate_database(self.saved), expected)
                assert_write_blocked()
                add_procurement(connection)

            copy_snapshot = backup.copy_snapshot
            add_procurement = migration._add_procurement
            with patch.object(backup, "copy_snapshot", side_effect=check_during_copy) as copy, \
                    patch.object(migration, "_add_procurement", side_effect=check_after_copy) as add:
                self.migrate()
            copy.assert_called_once()
            add.assert_called_once()
        self.assertEqual(self.rows(self.database, "SELECT stock FROM products WHERE code='A'"), [(13,)])
        self.assertEqual(self.rows(self.database, "PRAGMA user_version"), [(2,)])

    def test_failed_ddl_rolls_back_and_keeps_verified_v1_backup(self):
        self.create_v1(self.database)
        self.receipt(self.database, "A商店", 0)
        expected = backup.validate_database(self.database)
        before = self.database.read_bytes()

        def fail_after_ddl(connection):
            name, sql = next(migration.procurement_schema.definitions())
            self.assertEqual(name, "suppliers")
            connection.execute(sql)
            raise sqlite3.OperationalError("migration interrupted")

        with patch.object(migration, "_add_procurement", side_effect=fail_after_ddl):
            with self.assertRaisesRegex(sqlite3.OperationalError, "migration interrupted"):
                self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(backup.validate_database(self.saved), expected)

    def test_final_check_rolls_back_data_and_ddl_when_existing_rows_change(self):
        self.create_v1(self.database)
        self.receipt(self.database, "A商店", 100)
        expected = backup.validate_database(self.database)
        before = self.database.read_bytes()
        add_procurement = migration._add_procurement

        def corrupt_existing_rows(connection):
            add_procurement(connection)
            connection.execute("UPDATE sqlite_sequence SET seq = seq + 1 WHERE name='stock_movements'")

        with patch.object(migration, "_add_procurement", side_effect=corrupt_existing_rows):
            with self.assertRaisesRegex(schema.SchemaError, "sqlite_sequenceの既存行"):
                self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(backup.validate_database(self.saved), expected)

    def test_already_migrated_v2_is_rejected_without_duplicates(self):
        self.create_v1(self.database)
        self.receipt(self.database)
        self.migrate()
        before, saved_before = self.database.read_bytes(), self.saved.read_bytes()
        another = self.directory / "another-backup.sqlite3"
        with self.assertRaisesRegex(schema.SchemaError, "移行済み"):
            migration.migrate_v1_to_v2(self.database, another)
        self.assertFalse(another.exists())
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.saved.read_bytes(), saved_before)

    def test_unknown_version_is_rejected_without_backup(self):
        self.create_v1(self.database)
        with closing(schema._connect(self.database, "rw")) as connection:
            connection.execute("PRAGMA user_version = 99")
        before = self.database.read_bytes()
        with self.assertRaisesRegex(schema.UnsupportedSchemaError, "99"):
            self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.saved.exists())

    def test_v1_with_supported_extra_ddl_and_alternate_spelling_keeps_objects_and_rows(self):
        with closing(schema._connect(self.database, "rwc")) as connection, connection:
            for _, sql in schema.schema_definitions(1):
                connection.execute(sql.replace("    ", "  ").replace(
                    "CREATE TABLE stock_movements", 'CREATE TABLE "STOCK_MOVEMENTS"'))
            connection.execute("PRAGMA user_version = 1")
        with closing(InventoryStore(self.database)) as store:
            store.add_product("A", "ノート", 6, 2)
            store.receive("A", 1)
            store.update_product("A", "新商品名", 6, 3)
        with closing(schema._connect(self.database, "rw")) as connection, connection:
            connection.execute("CREATE INDEX extra_product_name ON products(name)")
            connection.execute("CREATE VIEW product_stocks AS SELECT stock FROM products")
            connection.execute("CREATE VIEW pragma_table_info AS SELECT 1 AS marker")
            connection.execute("UPDATE sqlite_sequence SET seq = seq + 50")

        queries = (
            "SELECT rowid, * FROM products ORDER BY rowid",
            "SELECT * FROM product_revisions ORDER BY id",
            "SELECT * FROM stock_movements ORDER BY id",
            "SELECT rowid, * FROM sqlite_sequence WHERE name != 'suppliers' ORDER BY rowid",
        )
        before = [self.rows(self.database, query) for query in queries]
        with closing(schema._connect(self.database, "ro")) as source:
            original_objects = schema._objects(source)
        expected = backup.validate_database(self.database)
        self.migrate()
        self.assertEqual(backup.validate_database(self.saved), expected)
        for query, rows in zip(queries, before):
            with self.subTest(query=query):
                self.assertEqual(self.rows(self.database, query), rows)
        with closing(schema._connect(self.database, "ro")) as reader, \
                closing(schema._connect(self.saved, "ro")) as saved:
            self.assertEqual(schema.validate_schema(reader), 2)
            new_names = dict(migration.procurement_schema.definitions())
            self.assertEqual(schema._objects(saved), original_objects)
            self.assertEqual([obj for obj in schema._objects(reader) if obj[1] not in new_names],
                             original_objects)
            self.assertEqual(reader.execute("SELECT marker FROM pragma_table_info").fetchone()[0], 1)
            self.assertEqual(reader.execute("SELECT stock FROM product_stocks").fetchone()[0], 6)

    def test_v2_name_collision_is_reported_without_changing_v1_or_existing_backup(self):
        self.create_v1(self.database)
        self.receipt(self.database, "A商店", 100)
        existing = self.directory / "existing-backup.sqlite3"
        restore_database(self.database, existing)
        existing_bytes = existing.read_bytes()

        cases = (
            ("suppliers", "CREATE VIEW suppliers AS SELECT DISTINCT supplier AS name "
                          "FROM stock_movements WHERE supplier IS NOT NULL"),
            ("Suppliers_No_Delete", "CREATE INDEX Suppliers_No_Delete ON products(name)"),
        )
        for index, (name, ddl) in enumerate(cases):
            with self.subTest(name=name):
                source = self.directory / f"collision-{index}.sqlite3"
                target = self.directory / f"before-v2-{index}.sqlite3"
                restore_database(existing, source)
                with closing(schema._connect(source, "rw")) as connection, connection:
                    connection.execute(ddl)
                    connection.execute("UPDATE sqlite_sequence SET seq = seq + 50")
                source_bytes = source.read_bytes()
                with closing(InventoryStore(source)) as store:
                    self.assertEqual(store.get_product("A").stock, 13)
                    self.assertEqual(schema.validate_schema(store._connection), 1)

                with self.assertRaisesRegex(RestoreError, "既存ファイル"):
                    migration.migrate_v1_to_v2(source, existing)
                self.assertEqual(source.read_bytes(), source_bytes)
                self.assertEqual(existing.read_bytes(), existing_bytes)

                with self.assertRaisesRegex(sqlite3.DatabaseError, name):
                    migration.migrate_v1_to_v2(source, target)
                self.assertEqual(source.read_bytes(), source_bytes)
                self.assertEqual(existing.read_bytes(), existing_bytes)
                self.assertEqual(backup.validate_database(source)["version"], 1)

    def test_missing_required_v1_definition_is_rejected_before_backup(self):
        self.create_v1(self.database)
        with closing(schema._connect(self.database, "rw")) as connection, connection:
            connection.execute("DROP TRIGGER stock_movements_no_update")
        before = self.database.read_bytes()
        with self.assertRaisesRegex(schema.SchemaError, "stock_movements_no_update"):
            self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.saved.exists())

    def test_closed_wal_source_migrates_and_backup_is_standalone_v1(self):
        self.create_v1(self.database)
        with closing(schema._connect(self.database, "rw")) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
        self.receipt(self.database, "A商店", 0)
        expected = backup.validate_database(self.database)

        failed_backup = self.directory / "wal-before-failure.sqlite3"
        add_procurement = migration._add_procurement

        def fail_after_seeding(connection):
            add_procurement(connection)
            raise sqlite3.OperationalError("migration interrupted")

        with patch.object(migration, "_add_procurement", side_effect=fail_after_seeding):
            with self.assertRaisesRegex(sqlite3.OperationalError, "migration interrupted"):
                migration.migrate_v1_to_v2(self.database, failed_backup)
        self.assertEqual(backup.validate_database(self.database), expected)
        self.assertEqual(backup.validate_database(failed_backup), expected)

        self.migrate()

        self.assertEqual(self.rows(self.database, "PRAGMA journal_mode"), [("wal",)])
        self.assertEqual(self.rows(self.database, "PRAGMA user_version"), [(2,)])
        self.assertEqual(self.rows(self.saved, "PRAGMA journal_mode"), [("delete",)])
        self.assertEqual(backup.validate_database(self.saved), expected)

    def test_nonhot_persist_and_truncate_journals_allow_migration(self):
        for mode in ("PERSIST", "TRUNCATE"):
            with self.subTest(mode=mode):
                source = self.directory / f"{mode}.sqlite3"
                saved = self.directory / f"{mode}-backup.sqlite3"
                self.create_v1(source)
                with closing(InventoryStore(source)) as store:
                    self.assertEqual(store._connection.execute(f"PRAGMA journal_mode = {mode}").fetchone()[0],
                                     mode.lower())
                    store.update_product("A", "ノート", 6, 3)
                self.assertTrue(Path(str(source) + "-journal").is_file())
                expected = backup.validate_database(source)
                migration.migrate_v1_to_v2(source, saved)
                self.assertEqual(self.rows(source, "PRAGMA user_version"), [(2,)])
                self.assertEqual(self.rows(source, "SELECT reorder_point FROM products WHERE code = 'A'"),
                                 [(3,)])
                self.assertEqual(backup.validate_database(saved), expected)

    def test_source_database_and_its_sidecar_names_are_reserved(self):
        self.create_v1(self.database)
        before = self.database.read_bytes()
        files = set(self.directory.iterdir())
        for suffix in ("", "-journal", "-wal", "-shm"):
            target = str(self.database) + suffix
            if os.name == "nt":
                target = target.upper().replace("\\", "/")
            with self.subTest(suffix=suffix), \
                    patch("schema._connect", side_effect=AssertionError("must not connect")):
                with self.assertRaisesRegex(RestoreError, "移行元DB本体・付随ファイル"):
                    migration.migrate_v1_to_v2(self.database, target)
                self.assertEqual(self.database.read_bytes(), before)
                self.assertEqual(set(self.directory.iterdir()), files)

    def test_hard_linked_source_is_refused_under_either_name_before_connecting(self):
        self.create_v1(self.database)
        alias = self.directory / "linked-v1.sqlite3"
        os.link(self.database, alias)
        before = self.database.read_bytes()
        for source in (self.database, alias):
            with self.subTest(source=source.name), \
                    patch("schema._connect", side_effect=AssertionError("must not connect")):
                with self.assertRaisesRegex(ValueError, "ハードリンク"):
                    migration.migrate_v1_to_v2(source, self.saved)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(alias.read_bytes(), before)
        self.assertFalse(self.saved.exists())

    def test_link_count_guard_runs_before_sqlite_connections(self):
        self.create_v1(self.database)
        before = self.database.read_bytes()
        real_stat = Path.stat

        def stat_with_alias(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == self.database and kwargs.get("follow_symlinks", True):
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=2)
            return info

        with patch.object(Path, "stat", new=stat_with_alias), \
                patch("schema._connect", side_effect=AssertionError("must not connect")):
            with self.assertRaisesRegex(ValueError, "ハードリンク"):
                self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.saved.exists())

    def test_v1_startup_backup_restore_and_explicit_migration_from_restored_v1(self):
        self.create_v1(self.database)
        receipt_id = self.receipt(self.database, "旧仕入先", 0)
        source_bytes = self.database.read_bytes()
        with closing(InventoryStore(self.database)) as store:
            self.assertEqual(store.get_product("A").stock, 13)
            self.assertEqual(schema.validate_schema(store._connection), 1)
        manager = backup.BackupManager(
            self.database, self.directory / "backups", state_root=self.directory / "state")
        old = manager.run(manual=True)
        self.assertTrue(old.success, old.message)
        old_bytes = old.path.read_bytes()
        expected = backup.validate_database(old.path)
        self.assertEqual(expected, backup.validate_database(self.database))
        self.assertEqual(expected["version"], 1)

        restored = self.directory / "restored-v1.sqlite3"
        self.assertEqual(restore_database(old.path, restored), restored)
        with closing(InventoryStore(restored)) as store:
            self.assertEqual(store.get_product("A").stock, 13)
            self.assertEqual(schema.validate_schema(store._connection), 1)
        self.assertEqual(backup.validate_database(restored), expected)
        migration.migrate_v1_to_v2(restored, self.saved)
        self.assertEqual(self.rows(restored, "PRAGMA user_version"), [(2,)])
        self.assertEqual(self.rows(restored, """
            SELECT receipt_movement_id, revision_no, supplier_name_snapshot, purchase_total_yen
            FROM receipt_procurement_revisions
        """), [(receipt_id, 0, "旧仕入先", 0)])
        self.assertEqual(backup.validate_database(self.saved), expected)
        self.assertEqual(old.path.read_bytes(), old_bytes)
        self.assertEqual(self.database.read_bytes(), source_bytes)
