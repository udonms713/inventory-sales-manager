"""Procurement schema acceptance using newly created disposable databases only."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import backup
import app
import schema
from csv_import import read_product_csv
from inventory import CancellationError, ConflictError, HistoryReader, InventoryStore, MAX_INTEGER, ValidationError
from migrate_v1_to_v2 import migrate_v1_to_v2
from receipts import ReceiptStore
from restore_backup import restore_database
from suppliers import SupplierStore


WORKSPACE = Path(__file__).resolve().parents[1]


class V2CreationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-schema-v2-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "new-v2.sqlite3"

    def test_explicit_creation_and_versioned_validation(self):
        schema.create_v2_database(self.database)
        connection = schema._connect(self.database, "ro")
        self.addCleanup(connection.close)
        self.assertEqual(schema.validate_schema(connection), 2)
        self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertEqual({row[1] for row in schema._objects(connection) if row[0] == "table"},
                         {"products", "product_revisions", "stock_movements", "suppliers",
                          "receipt_procurement_revisions"})

    def test_normal_creation_still_uses_v1(self):
        connection = schema.open_database(self.database)
        self.addCleanup(connection.close)
        self.assertEqual(schema.SCHEMA_VERSION, 1)
        self.assertEqual(schema.validate_schema(connection), 1)
        self.assertEqual(schema._classify(connection), "current")
        self.assertNotIn("suppliers", {row[1] for row in schema._objects(connection)})

    def assert_validation_with_external_connections(self, path, expected_version):
        settings = ("foreign_keys", "query_only", "busy_timeout")
        before = path.read_bytes()
        for mode, begin in (("ro", False), ("ro", True), ("rw", True)):
            for factory in (None, sqlite3.Row):
                with self.subTest(version=expected_version, mode=mode, begin=begin, factory=factory):
                    uri = path.as_uri() + f"?mode={mode}"
                    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as connection:
                        connection.execute("PRAGMA foreign_keys=ON")
                        connection.execute("PRAGMA query_only=ON")
                        connection.execute("PRAGMA busy_timeout=1234")
                        initial_settings = [connection.execute(f"PRAGMA {key}").fetchone()
                                            for key in settings]
                        if begin:
                            connection.execute("BEGIN")
                        connection.row_factory = factory
                        if expected_version is None:
                            with self.assertRaises(schema.SchemaError):
                                schema.validate_schema(connection)
                        else:
                            self.assertEqual(schema.validate_schema(connection), expected_version)
                        self.assertIs(connection.row_factory, factory)
                        self.assertIsNone(connection.isolation_level)
                        self.assertIs(connection.text_factory, str)
                        self.assertEqual(connection.in_transaction, begin)
                        self.assertEqual(connection.total_changes, 0)
                        connection.row_factory = None
                        self.assertEqual([connection.execute(f"PRAGMA {key}").fetchone()
                                          for key in settings], initial_settings)
                    self.assertEqual(path.read_bytes(), before)

    def test_public_validation_accepts_v1_and_v2_with_external_row_factories(self):
        schema.open_database(self.database).close()
        v2 = self.directory / "v2-external.sqlite3"
        schema.create_v2_database(v2)
        self.assert_validation_with_external_connections(self.database, 1)
        self.assert_validation_with_external_connections(v2, 2)

    def test_public_validation_rejects_invalid_v1_and_v2_with_external_row_factories(self):
        schema.open_database(self.database).close()
        v2 = self.directory / "v2-external.sqlite3"
        schema.create_v2_database(v2)
        for path in (self.database, v2):
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("DROP TRIGGER stock_movements_no_delete")
            self.assert_validation_with_external_connections(path, None)

    def test_normal_open_accepts_v2_without_changes(self):
        schema.create_v2_database(self.database)
        before = self.database.read_bytes()
        with patch("schema._validate_v2_schema", wraps=schema._validate_v2_schema) as validate, \
                patch("schema._connect", wraps=schema._connect) as connect, \
                closing(schema.open_database(self.database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(connection.total_changes, 0)
            self.assertFalse(connection.in_transaction)
            self.assertEqual(validate.call_count, 2)
            self.assertEqual([call.args[1] for call in connect.call_args_list], ["ro", "rw"])
        self.assertEqual(self.database.read_bytes(), before)

    def test_application_store_and_reader_accept_v2_without_changes(self):
        schema.create_v2_database(self.database)
        before = self.database.read_bytes()
        for opener in (InventoryStore, HistoryReader):
            with self.subTest(opener=opener.__name__):
                with closing(opener(self.database)) as store:
                    self.assertEqual(schema.validate_schema(store._connection), 2)
                    self.assertEqual(store.list_stock_history().items, ())
                    self.assertEqual(store.list_product_history().items, ())
                    self.assertEqual(store._connection.total_changes, 0)
                self.assertEqual(self.database.read_bytes(), before)

    def test_normal_startup_accepts_populated_v1_and_v2_without_changing_data(self):
        for version in (1, 2):
            with self.subTest(version=version):
                path = self.directory / f"startup-{version}.sqlite3"
                if version == 2:
                    schema.create_v2_database(path)
                with closing(InventoryStore(path)) as store:
                    store.add_product("A", "通常起動の商品", 6, 2)
                    store.receive("A", 1, 2)
                before = path.read_bytes()
                observed = []

                def inspect_store(store, **kwargs):
                    observed.append((schema.validate_schema(store._connection), store.get_product("A")))
                    return view.return_value

                # 起動経路のDB接続は実物。GUIと既定バックアップ先へのアクセスだけを置換する。
                with patch("app.InventoryApp", side_effect=inspect_store) as view, \
                        patch("app.BackupManager") as manager:
                    with patch("app.prepare_database", return_value=path):
                        self.assertEqual(app.main([]), 0)
                    view.assert_called_once()
                    view.return_value.mainloop.assert_called_once_with()
                    manager.assert_called_once_with(path, backup_root=app.demo_paths.root() / "backups",
                                                    state_root=app.demo_paths.root() / "backup-status")
                    opened = view.call_args.args[0]
                self.assertEqual(len(observed), 1)
                self.assertEqual(observed[0][0], version)
                self.assertEqual((observed[0][1].code, observed[0][1].name, observed[0][1].stock),
                                 ("A", "通常起動の商品", 8))
                self.assertEqual(path.read_bytes(), before)
                with self.assertRaises(sqlite3.ProgrammingError):
                    opened._connection.execute("SELECT 1")

    def test_v2_product_stock_operations_and_history_use_normal_connections(self):
        schema.create_v2_database(self.database)
        with closing(InventoryStore(self.database)) as store:
            store.add_product("A", "変更前", 6, 2)
            updated = store.update_product("A", "変更後", 12, 3)
            self.assertEqual((updated.name, updated.case_size, updated.reorder_point), ("変更後", 12, 3))
            before = self.database.read_bytes()
            with self.assertRaises(ConflictError):
                store.receive("A", 1, 2, expected_case_size=6)
            self.assertEqual(self.database.read_bytes(), before)
            self.assertEqual(store.receive("A", "1", "2", expected_case_size=12).stock, 14)
            connection = store._connection
            first_receipt = tuple(connection.execute("SELECT * FROM stock_movements").fetchone())
            self.assertEqual(store.ship("A", "3").stock, 11)
            shipment = store.list_stock_history(kind="shipment").items[0]
            self.assertEqual(store.cancel_shipment(shipment.id).stock, 14)
            self.assertEqual(store.adjust_stock("A", -2, "OTHER").stock, 12)
            self.assertEqual(store.receive("A", bottles=1).stock, 13)
            receipt = store.list_stock_history(kind="receipt").items[0]
            self.assertEqual(store.cancel_receipt(receipt.id).stock, 12)
            movements = connection.execute("SELECT * FROM stock_movements ORDER BY id").fetchall()
            self.assertEqual([(row["kind"], row["quantity_delta"]) for row in movements],
                             [("receipt", 14), ("shipment", -3), ("reversal", 3),
                              ("adjustment", -2), ("receipt", 1), ("reversal", -1)])
            self.assertEqual(tuple(movements[0]), first_receipt)
            self.assertEqual(sum(row["quantity_delta"] for row in movements), store.get_product("A").stock)
            self.assertEqual([tuple(row) for row in connection.execute("""
                SELECT receipt_movement_id, revision_no, supplier_id, supplier_name_snapshot, purchase_total_yen
                FROM receipt_procurement_revisions ORDER BY receipt_movement_id
            """)], [(movements[0]["id"], 0, None, None, None), (receipt.id, 0, None, None, None)])
            before = self.database.read_bytes()
            with closing(store.open_history_reader()) as reader:
                self.assertIsNot(reader._connection, connection)
                revisions = reader.list_product_history("A").items
                self.assertEqual([(row.operation, row.after.name, row.after.case_size) for row in revisions],
                                 [("update", "変更後", 12), ("create", "変更前", 6)])
                self.assertEqual(len(reader.list_stock_history(product_code="A").items), 6)
                self.assertEqual(reader.get_product_history(revisions[0].id), revisions[0])
                detail = reader.get_stock_history(receipt.id)
                self.assertEqual((detail.stock_before, detail.stock_after, detail.reversal_id),
                                 (12, 13, movements[-1]["id"]))
                with self.assertRaises(sqlite3.OperationalError):
                    reader._connection.execute("UPDATE products SET stock = 0")
            self.assertEqual(self.database.read_bytes(), before)
            self.assertEqual(schema.validate_schema(connection), 2)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_v2_csv_import_preserves_existing_products_histories_and_procurement(self):
        schema.create_v2_database(self.database)
        with closing(InventoryStore(self.database)) as store:
            store.add_product("OLD", "既存商品", 6, 0)
            store.receive("OLD", bottles=2)
            connection = store._connection
            ddl = schema._objects(connection)
            old_product = store.get_product("OLD")
            old_revisions = store.list_product_history("OLD").items
            old_movements = store.list_stock_history(product_code="OLD").items
            procurement = connection.execute("SELECT * FROM receipt_procurement_revisions").fetchall()
            csv_path = self.directory / "new-products.csv"
            csv_path.write_text("商品コード,商品名,ケース入数,発注点,初期在庫数\n"
                                "B,ノート,12,2,24\nC,赤ペン,6,0,0\n", encoding="utf-8")
            before = self.database.read_bytes()
            rows = store.prepare_product_import(read_product_csv(csv_path))
            self.assertEqual(self.database.read_bytes(), before)
            result = store.import_products(rows)
            self.assertEqual((result.product_count, result.total_stock), (2, 24))
            self.assertEqual(store.get_product("OLD"), old_product)
            self.assertEqual(store.list_product_history("OLD").items, old_revisions)
            self.assertEqual(store.list_stock_history(product_code="OLD").items, old_movements)
            self.assertEqual(connection.execute("SELECT * FROM receipt_procurement_revisions").fetchall(), procurement)
            self.assertEqual(schema._objects(connection), ddl)
            for code, stock in (("B", 24), ("C", 0)):
                self.assertEqual(store.get_product(code).stock, stock)
                movement = store.list_stock_history(product_code=code).items
                self.assertEqual([(row.kind, row.quantity_delta) for row in movement], [("opening", stock)])
            before = self.database.read_bytes()
            with self.assertRaises(ValidationError):
                store.import_products(rows)
            self.assertEqual(self.database.read_bytes(), before)
            self.assertEqual(backup.validate_database(self.database)["version"], 2)

    def test_v1_and_v2_backup_restore_preserve_all_tables_and_source(self):
        for version in (1, 2):
            with self.subTest(version=version):
                path = self.directory / f"source-{version}.sqlite3"
                if version == 2:
                    schema.create_v2_database(path)
                with closing(InventoryStore(path)) as store:
                    store.add_product("A", "バックアップ商品", 6, 0)
                    store.receive("A", 1, 2)
                if version == 2:
                    with closing(SupplierStore(path)) as suppliers, closing(ReceiptStore(path)) as receipts:
                        supplier = suppliers.add_supplier("保存時仕入先")
                        receipts.receive("A", bottles=1, supplier_id=supplier.id, purchase_total_yen=100)
                        receipt_id = receipts._connection.execute("SELECT max(id) FROM stock_movements").fetchone()[0]
                        receipts.revise_procurement(receipt_id, expected_revision_no=0,
                                                   purchase_total_yen=200, reason="金額訂正")
                        suppliers.rename_supplier(supplier.id, "変更後仕入先")
                        suppliers.deactivate_supplier(supplier.id)
                with closing(schema._connect(path, "ro")) as connection:
                    ddl = schema._objects(connection)
                    tables = [name for kind, name, _, _ in ddl if kind == "table"] + ["sqlite_sequence"]
                    before_rows = {table: [tuple(row) for row in connection.execute(
                        f'SELECT * FROM "{table}" ORDER BY 1, 2')] for table in tables}
                before = path.read_bytes()
                expected = backup.validate_database(path)
                self.assertEqual(expected["version"], version)
                manager = backup.BackupManager(path, self.directory / f"backups-{version}",
                                               state_root=self.directory / f"state-{version}")
                result = manager.run(manual=True)
                self.assertTrue(result.success, result.message)
                self.assertEqual(backup.validate_database(result.path), expected)
                backup_bytes = result.path.read_bytes()
                restored = self.directory / f"restored-{version}.sqlite3"
                self.assertEqual(restore_database(result.path, restored), restored)
                self.assertEqual(backup.validate_database(restored), expected)
                with closing(InventoryStore(restored)) as store, closing(HistoryReader(restored)) as reader:
                    self.assertEqual(store.get_product("A").stock, 8 if version == 1 else 9)
                    self.assertEqual(len(reader.list_stock_history().items), 1 if version == 1 else 2)
                    self.assertEqual(schema._objects(store._connection), ddl)
                    self.assertEqual({table: [tuple(row) for row in store._connection.execute(
                        f'SELECT * FROM "{table}" ORDER BY 1, 2')] for table in tables}, before_rows)
                if version == 2:
                    self.assertEqual(before_rows["suppliers"], [(supplier.id, "変更後仕入先", 0)])
                    self.assertEqual(len(before_rows["receipt_procurement_revisions"]), 3)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(result.path.read_bytes(), backup_bytes)

    def test_normal_entrypoints_reject_legacy_before_writable_open(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(schema.PRODUCTS_SQL)
            connection.execute("INSERT INTO products VALUES ('OLD', '旧商品', 6, 2, 7)")
        before = self.database.read_bytes()
        for opener in (schema.open_database, InventoryStore, HistoryReader, backup.validate_database):
            with self.subTest(opener=opener.__name__), patch("schema._connect", wraps=schema._connect) as connect:
                with self.assertRaises(schema.MigrationRequiredError):
                    opener(self.database)
                self.assertEqual([call.args[1] for call in connect.call_args_list], ["ro"])
                self.assertEqual(self.database.read_bytes(), before)

    def test_existing_v1_to_v2_migration_keeps_backup_and_supports_normal_reopening(self):
        with closing(InventoryStore(self.database)) as store:
            store.add_product("A", "移行商品", 6, 2)
            store.receive("A", 1, 2)
        expected_v1 = backup.validate_database(self.database)
        saved = self.directory / "before-v2.sqlite3"
        migrate_v1_to_v2(self.database, saved)
        self.assertEqual(backup.validate_database(saved), expected_v1)
        before = self.database.read_bytes()
        with closing(InventoryStore(self.database)) as store, closing(HistoryReader(self.database)) as reader:
            self.assertEqual(schema.validate_schema(store._connection), 2)
            self.assertEqual(store.get_product("A").stock, 8)
            self.assertEqual(len(reader.list_stock_history().items), 1)
            self.assertEqual([tuple(row) for row in store._connection.execute(
                "SELECT revision_no, supplier_id, purchase_total_yen FROM receipt_procurement_revisions")],
                [(0, None, None)])
        self.assertEqual(self.database.read_bytes(), before)

    def test_existing_files_are_refused_before_connecting(self):
        for name, contents in (("empty.sqlite3", b""), ("not-sqlite.sqlite3", b"untouched")):
            with self.subTest(name=name):
                path = self.directory / name
                path.write_bytes(contents)
                with patch("schema._connect", side_effect=AssertionError("must not connect")):
                    with self.assertRaises(FileExistsError):
                        schema.create_v2_database(path)
                self.assertEqual(path.read_bytes(), contents)

    def test_existing_v1_is_not_migrated(self):
        connection = schema.open_database(self.database)
        connection.close()
        before = self.database.read_bytes()
        with patch("schema._connect", side_effect=AssertionError("must not connect")):
            with self.assertRaises(FileExistsError):
                schema.create_v2_database(self.database)
        self.assertEqual(self.database.read_bytes(), before)

    def test_existing_v2_is_not_reinitialized(self):
        schema.create_v2_database(self.database)
        before = self.database.read_bytes()
        with self.assertRaises(FileExistsError):
            schema.create_v2_database(self.database)
        self.assertEqual(self.database.read_bytes(), before)

    def test_relative_path_is_refused_before_connecting(self):
        with patch("schema._connect", side_effect=AssertionError("must not connect")):
            with self.assertRaises(schema.SchemaError):
                schema.create_v2_database("relative-v2.sqlite3")

    def test_existing_sidecars_are_refused_without_creating_database(self):
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                path = self.directory / (suffix[1:] + ".sqlite3")
                sidecar = Path(str(path) + suffix)
                sidecar.write_bytes(b"do not open or recover")
                with patch("schema._connect", side_effect=AssertionError("must not connect")):
                    with self.assertRaises(schema.SchemaError):
                        schema.create_v2_database(path)
                self.assertFalse(path.exists())
                self.assertEqual(sidecar.read_bytes(), b"do not open or recover")

    def assert_empty_failed_creation(self):
        connection = schema._connect(self.database, "ro")
        try:
            self.assertEqual(schema._objects(connection), [])
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 0)
        finally:
            connection.close()

    def test_failure_after_partial_ddl_rolls_back_schema_and_version(self):
        original = schema.schema_definitions

        def failing(version):
            for index, definition in enumerate(original(version)):
                if index == 4:
                    raise sqlite3.OperationalError("injected DDL failure")
                yield definition

        with patch("schema.schema_definitions", side_effect=failing):
            with self.assertRaises(sqlite3.OperationalError):
                schema.create_v2_database(self.database)
        self.assert_empty_failed_creation()

    def test_final_validation_failure_rolls_back_all_ddl_and_version(self):
        with patch("schema.validate_schema", side_effect=schema.SchemaError("injected validation")):
            with self.assertRaises(schema.SchemaError):
                schema.create_v2_database(self.database)
        self.assert_empty_failed_creation()

    def test_connection_failure_preserves_owned_file_without_partial_schema(self):
        with patch("schema._connect", side_effect=sqlite3.OperationalError("injected connection")):
            with self.assertRaises(sqlite3.OperationalError):
                schema.create_v2_database(self.database)
        self.assertEqual(self.database.read_bytes(), b"")

    def test_public_validation_reads_main_with_temp_and_attached_products(self):
        for version in (1, 2):
            with self.subTest(version=version):
                path = self.directory / f"metadata-{version}.sqlite3"
                if version == 1:
                    schema.open_database(path).close()
                else:
                    schema.create_v2_database(path)
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
                    reader.execute("ATTACH ':memory:' AS auxiliary")
                    reader.execute("CREATE TABLE auxiliary.products(wrong_column)")
                    reader.execute("CREATE TEMP TABLE products(wrong_column)")
                    reader.execute("BEGIN")
                    self.assertEqual(schema.validate_schema(reader), version)
                    self.assertTrue(reader.in_transaction)

    def test_validation_cannot_mix_a_version_with_later_ddl(self):
        schema.create_v2_database(self.database)
        trigger = dict(schema.schema_definitions(2))["stock_movements_no_delete"]
        uri = self.database.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(self.database)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            writer.execute("DROP TRIGGER stock_movements_no_delete")
            original_version = schema._version
            observed = []

            def publish_after_version_read(connection):
                observed.append(original_version(connection))
                with writer:
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute(trigger)
                    writer.execute("PRAGMA user_version=99")
                return observed[-1]

            with closing(sqlite3.connect(uri, uri=True)) as reader:
                with patch("schema._version", side_effect=publish_after_version_read):
                    with self.assertRaisesRegex(schema.SchemaError, "正規の定義"):
                        schema.validate_schema(reader)
                self.assertEqual(observed, [2])
                self.assertFalse(reader.in_transaction)
                self.assertEqual(reader.execute("PRAGMA user_version").fetchone(), (99,))
                self.assertIsNotNone(reader.execute(
                    "SELECT 1 FROM main.sqlite_schema WHERE name='stock_movements_no_delete'").fetchone())
                with self.assertRaises(schema.UnsupportedSchemaError):
                    schema.validate_schema(reader)
                self.assertFalse(reader.in_transaction)

    def test_validation_leaves_no_owned_transaction_after_lock_error(self):
        schema.create_v2_database(self.database)
        before = self.database.read_bytes()
        with closing(sqlite3.connect(self.database)) as writer, closing(sqlite3.connect(
                self.database.as_uri() + "?mode=ro", uri=True, timeout=0)) as reader:
            writer.execute("BEGIN EXCLUSIVE")
            with self.assertRaises(sqlite3.OperationalError) as caught:
                schema.validate_schema(reader)
            self.assertEqual(caught.exception.sqlite_errorcode & 255, sqlite3.SQLITE_BUSY)
            self.assertFalse(reader.in_transaction)
            self.assertTrue(writer.in_transaction)
            writer.rollback()
            self.assertEqual(schema.validate_schema(reader), 2)
            self.assertFalse(reader.in_transaction)
        self.assertEqual(self.database.read_bytes(), before)


class ProcurementFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-procurement-v2-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "procurement.sqlite3"
        schema.create_v2_database(self.database)
        self.connection = schema._connect(self.database, "rw")
        self.addCleanup(self.connection.close)
        with self.connection:
            self.a = self.connection.execute("INSERT INTO suppliers(name) VALUES ('A商店')").lastrowid
            self.b = self.connection.execute("INSERT INTO suppliers(name) VALUES ('B商店')").lastrowid
            self.connection.execute("INSERT INTO products VALUES ('A', '商品', 6, 0, 0)")
            self.product_revision = self.connection.execute("""
                INSERT INTO product_revisions
                    (product_code, operation, business_date, recorded_at, name, case_size, reorder_point)
                VALUES ('A', 'create', '2026-11-06', '2026-11-05T15:00:00.000000Z', '商品', 6, 0)
            """).lastrowid

    def snapshot(self):
        return {table: [tuple(row) for row in self.connection.execute(
            f"SELECT * FROM {table} ORDER BY {order}")]
            for table, order in (("products", "code"), ("product_revisions", "id"),
                                 ("stock_movements", "id"), ("suppliers", "id"),
                                 ("receipt_procurement_revisions", "receipt_movement_id, revision_no"),
                                 ("sqlite_sequence", "name"))}

    def rejected(self, statement, arguments=()):
        before = self.snapshot()
        with self.assertRaises(sqlite3.IntegrityError) as caught:
            with self.connection:
                self.connection.execute(statement, arguments)
        self.assertEqual(self.snapshot(), before)
        return caught.exception

    def store(self):
        # 制約試験では、既存のfixture接続とトランザクションを共有する。
        with patch("schema.open_database", return_value=self.connection):
            return InventoryStore(self.database)

    def receipt(self, supplier=None, amount=None, *, stock_increase=6, **changes):
        values = dict(product_code="A", product_revision_id=self.product_revision, kind="receipt",
                      quantity_delta=6, business_date="2026-11-06",
                      recorded_at="2026-11-06T01:00:00.123456Z", receive_cases=1,
                      receive_bottles=0, case_size_at_receipt=6, supplier=supplier,
                      purchase_total_yen=amount)
        values.update(changes)
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute(
                "UPDATE products SET stock = stock + ? WHERE code = 'A'", (stock_increase,))
            cursor = self.connection.execute(
                f"INSERT INTO stock_movements ({columns}) VALUES ({placeholders})",
                tuple(values.values()),
            )
            self.assertEqual(cursor.rowcount, 1)
        return cursor.lastrowid

    def latest(self, receipt):
        return dict(self.connection.execute("""
            SELECT * FROM receipt_procurement_revisions
            WHERE receipt_movement_id = ? ORDER BY revision_no DESC LIMIT 1
        """, (receipt,)).fetchone())

    def revision_values(self, receipt, **changes):
        values = self.latest(receipt)
        values.update(revision_no=values["revision_no"] + 1, reason=None,
                      business_date="2026-11-07", recorded_at="2026-11-06T15:00:00.000000Z")
        values.update(changes)
        return values

    @staticmethod
    def revision_sql(values, *, policy="", suffix=""):
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        return (f"INSERT {policy} INTO receipt_procurement_revisions ({columns}) "
                f"VALUES ({placeholders}) {suffix}", tuple(values.values()))

    def revise(self, receipt, **changes):
        statement, arguments = self.revision_sql(self.revision_values(receipt, **changes))
        with self.connection:
            self.connection.execute(statement, arguments)

    def reject_revision(self, receipt, **changes):
        self.rejected(*self.revision_sql(self.revision_values(receipt, **changes)))


class SupplierConstraintTests(ProcurementFixture):
    def test_name_boundaries_and_verbatim_uniqueness(self):
        for name in ("一", "名" * 100, "a商店", "Ａ商店", "A SHOP", "A Shop"):
            with self.connection:
                self.connection.execute("INSERT INTO suppliers(name) VALUES (?)", (name,))
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0], 8)

    def test_empty_long_nul_and_noncanonical_names_are_rejected(self):
        for name in (None, "", " " * 2, "名" * 101, " A", "A ", "\tA", "A\u3000",
                     "\u00a0A", "A\x00" + "名" * 101, b"bytes"):
            with self.subTest(name=repr(name)):
                self.rejected("INSERT INTO suppliers(name) VALUES (?)", (name,))

    def test_canonical_sql_whitespace_matches_python_strip(self):
        # Every current Unicode whitespace edge is rejected; APIs must strip it.
        for char in map(chr, range(0x110000)):
            if char.isspace():
                for name in (char + "名", "名" + char):
                    with self.subTest(code=ord(char), name=repr(name)):
                        self.rejected("INSERT INTO suppliers(name) VALUES (?)", (name,))

    def test_active_flag_must_be_zero_or_one(self):
        for value in (None, -1, 2, 0.5, "invalid", b"1"):
            with self.subTest(value=value):
                self.rejected("INSERT INTO suppliers(name, is_active) VALUES ('新規', ?)", (value,))
                self.rejected("UPDATE suppliers SET is_active = ? WHERE id = ?",
                              (value, self.a))

    def test_duplicate_inactive_name_is_still_reserved(self):
        with self.connection:
            self.connection.execute("UPDATE suppliers SET is_active = 0 WHERE id = ?", (self.a,))
        self.rejected("INSERT INTO suppliers(name) VALUES ('A商店')")
        with self.connection:
            self.connection.execute("UPDATE suppliers SET is_active = 1 WHERE id = ?", (self.a,))
        self.assertEqual(self.connection.execute("SELECT id FROM suppliers WHERE name='A商店'").fetchone()[0],
                         self.a)

    def test_physical_delete_is_rejected(self):
        self.rejected("DELETE FROM suppliers WHERE id = ?", (self.a,))

    def test_duplicate_supplier_name_on_update_is_rejected(self):
        self.rejected("UPDATE suppliers SET name = 'B商店' WHERE id = ?", (self.a,))


class ProcurementConstraintTests(ProcurementFixture):
    def create_non_receipt_movements(self, receipt):
        store = self.store()
        path = self.directory / "initial-stock.csv"
        path.write_text("商品コード,商品名,ケース入数,発注点,初期在庫数\nB,別商品,6,0,6\n",
                        encoding="utf-8")
        store.import_products(read_product_csv(path))
        store.ship("B", 1)
        store.adjust_stock("B", 1, "OTHER")
        # Cancel the receipt so the shipment remains eligible under the cancellation guard.
        store.cancel_receipt(receipt)
        movements = self.connection.execute("""
            SELECT m.id, m.kind, m.supplier, m.purchase_total_yen, m.business_date, m.recorded_at,
                   s.id AS supplier_id
            FROM stock_movements AS m
            LEFT JOIN suppliers AS s ON s.name = m.supplier AND s.is_active = 1
            WHERE m.kind != 'receipt' ORDER BY m.id
        """).fetchall()
        self.assertCountEqual([row["kind"] for row in movements],
                              ["opening", "shipment", "adjustment", "reversal"])
        return movements

    def test_invalid_movement_fields_roll_back_stock(self):
        cases = (
            dict(product_code=None), dict(product_revision_id=None),
            dict(kind=None), dict(kind="invalid"), dict(quantity_delta=None),
            dict(quantity_delta="6x"), dict(quantity_delta=0), dict(quantity_delta=-6),
            dict(business_date=None), dict(business_date=""), dict(business_date=b"date"),
            dict(recorded_at=None), dict(recorded_at=""), dict(recorded_at=b"time"),
            dict(receive_cases=0), dict(receive_cases=None), dict(receive_cases=1.5),
            dict(receive_cases=-1), dict(receive_cases=2**62),
            dict(receive_bottles=None), dict(receive_bottles=-1), dict(receive_bottles=b"0"),
            dict(case_size_at_receipt=None), dict(case_size_at_receipt=0),
            dict(case_size_at_receipt=6.5), dict(sale_unit_price_yen=-1),
            dict(sale_unit_price_yen=1.5), dict(reversal_of_id=1), dict(id="invalid"),
            dict(id=0), dict(id=-1),
        )
        before = self.snapshot()
        for changes in cases:
            with self.subTest(changes=changes):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.receipt(**changes)
                self.assertEqual(self.snapshot(), before)

    def test_bad_receipt_references_roll_back_stock(self):
        with self.connection:
            self.connection.execute("INSERT INTO products VALUES ('B', '別商品', 6, 0, 0)")
            other_revision = self.connection.execute("""
                INSERT INTO product_revisions
                    (product_code, operation, business_date, recorded_at, name, case_size, reorder_point)
                VALUES ('B', 'create', '2026-11-06', '2026-11-06T00:00:00Z', '別商品', 6, 0)
            """).lastrowid
        self.assertEqual(self.connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        before = self.snapshot()
        for changes in (dict(product_revision_id=999999), dict(product_revision_id=other_revision),
                        dict(product_revision_id="invalid"), dict(product_code="missing")):
            with self.subTest(changes=changes):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.receipt(**changes)
                self.assertEqual(self.snapshot(), before)

    def test_receipt_id_conflict_preserves_stock_and_cancelled_history(self):
        receipt = self.receipt()
        self.store().cancel_receipt(receipt)
        before = self.snapshot()
        with self.assertRaises(sqlite3.IntegrityError):
            self.receipt(id=receipt)
        self.assertEqual(self.snapshot(), before)

    def test_valid_receipts_keep_stock_ledger_and_revision_zero_in_step(self):
        for cases, units in ((0, 6), (1, 0), (2, 1)):
            with self.subTest(cases=cases, units=units):
                quantity = cases * 6 + units
                receipt = self.receipt("A商店", 0, receive_cases=cases, receive_bottles=units,
                                       quantity_delta=quantity, stock_increase=quantity)
                initial = self.latest(receipt)
                self.assertEqual((initial["revision_no"], initial["supplier_id"],
                                  initial["purchase_total_yen"]), (0, self.a, 0))
        stock = self.connection.execute("SELECT stock FROM products WHERE code='A'").fetchone()[0]
        movements, balance = self.connection.execute(
            "SELECT count(*), sum(quantity_delta) FROM stock_movements WHERE product_code='A'"
        ).fetchone()
        self.assertEqual((stock, movements, balance), (25, 3, 25))
        self.assertEqual(self.connection.execute(
            "SELECT count(*) FROM receipt_procurement_revisions"
        ).fetchone()[0], 3)

    def test_initial_snapshot_for_all_four_optional_states(self):
        for supplier, amount in ((None, None), ("A商店", None), (None, 0), ("A商店", 9999999)):
            with self.subTest(supplier=supplier, amount=amount):
                receipt = self.receipt(supplier, amount)
                initial = self.latest(receipt)
                self.assertEqual(initial, dict(
                    receipt_movement_id=receipt, revision_no=0,
                    supplier_id=self.a if supplier is not None else None,
                    supplier_name_snapshot=supplier, purchase_total_yen=amount, reason=None,
                    business_date="2026-11-06", recorded_at="2026-11-06T01:00:00.123456Z"))

    def test_initial_invalid_amount_rolls_back_receipt_and_stock(self):
        before = self.snapshot()
        for amount in (-1, 10000000, 1.5, "invalid", b"123"):
            with self.subTest(amount=amount):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.receipt(amount=amount)
                self.assertEqual(self.snapshot(), before)

    def test_initial_invalid_supplier_rolls_back_receipt_and_stock(self):
        with self.connection:
            self.connection.execute("UPDATE suppliers SET is_active=0 WHERE id=?", (self.b,))
        for supplier in ("不明", "", " A商店", "B商店"):
            with self.subTest(supplier=supplier):
                before = self.snapshot()
                with self.assertRaises(sqlite3.IntegrityError):
                    self.receipt(supplier=supplier)
                self.assertEqual(self.snapshot(), before)

    def test_initial_failure_or_ignore_cannot_leave_receipt_without_snapshot(self):
        for action in ("ABORT, 'injected'", "IGNORE"):
            with self.subTest(action=action):
                self.connection.execute(f"""
                    CREATE TEMP TRIGGER reject_initial BEFORE INSERT ON receipt_procurement_revisions
                    WHEN NEW.revision_no = 0 BEGIN SELECT RAISE({action}); END
                """)
                before = self.snapshot()
                try:
                    with self.assertRaises(sqlite3.IntegrityError):
                        self.receipt()
                    self.assertEqual(self.snapshot(), before)
                finally:
                    self.connection.execute("DROP TRIGGER reject_initial")

    def test_initial_failure_aborts_the_insert_even_if_caller_catches_error(self):
        self.connection.execute("""CREATE TEMP TRIGGER ignore_initial
            BEFORE INSERT ON receipt_procurement_revisions
            BEGIN SELECT RAISE(IGNORE); END""")
        before = self.snapshot()
        with self.connection:
            with self.assertRaises(sqlite3.IntegrityError):
                self.connection.execute("""INSERT INTO stock_movements
                    (product_code, product_revision_id, kind, quantity_delta, business_date,
                     recorded_at, receive_cases, receive_bottles, case_size_at_receipt)
                    VALUES ('A', ?, 'receipt', 6, '2026-11-06', '2026-11-06T00:00:00Z', 1, 0, 6)
                """, (self.product_revision,))
        self.assertEqual(self.snapshot(), before)

    def test_existing_receive_transaction_rolls_back_when_revision_zero_cannot_be_saved(self):
        # Only the opener is replaced in this test. Exercise the actual receive
        # transaction with a disposable v2 connection and catch outside it.
        store = self.store()
        self.connection.execute("""CREATE TEMP TRIGGER ignore_initial_for_receive
            BEFORE INSERT ON receipt_procurement_revisions
            BEGIN SELECT RAISE(IGNORE); END""")
        before = self.snapshot()
        with self.assertRaises(sqlite3.IntegrityError):
            store.receive("A", 1, 0)
        self.assertFalse(self.connection.in_transaction)
        self.assertEqual(self.snapshot(), before)
        self.connection.execute("DROP TRIGGER ignore_initial_for_receive")
        self.assertEqual(store.receive("A", 1, 0).stock, 6)
        receipt = self.connection.execute("SELECT id FROM stock_movements").fetchone()[0]
        self.assertEqual(self.latest(receipt)["revision_no"], 0)

    def test_non_receipts_do_not_generate_initial_snapshots(self):
        receipt = self.receipt()
        self.create_non_receipt_movements(receipt)
        rows = self.connection.execute(
            "SELECT receipt_movement_id, revision_no FROM receipt_procurement_revisions").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(receipt, 0)])

    def test_consecutive_snapshots_support_correction_clear_and_reentry(self):
        receipt = self.receipt()
        self.revise(receipt, supplier_id=self.a, supplier_name_snapshot="A商店", purchase_total_yen=12000)
        self.revise(receipt, supplier_id=self.b, supplier_name_snapshot="B商店", reason="仕入先訂正")
        self.revise(receipt, purchase_total_yen=11800, reason="金額訂正")
        self.revise(receipt, supplier_id=None, supplier_name_snapshot=None,
                    purchase_total_yen=None, reason="未確定へ戻す")
        self.revise(receipt, purchase_total_yen=0, reason="再入力")
        rows = [tuple(row) for row in self.connection.execute("""
            SELECT revision_no, supplier_id, purchase_total_yen FROM receipt_procurement_revisions
            WHERE receipt_movement_id = ? ORDER BY revision_no
        """, (receipt,))]
        self.assertEqual(rows, [(0, None, None), (1, self.a, 12000), (2, self.b, 12000),
                                (3, self.b, 11800), (4, None, None), (5, None, 0)])

    def test_null_and_zero_are_distinct_changes(self):
        receipt = self.receipt()
        self.revise(receipt, purchase_total_yen=0)
        self.reject_revision(receipt, purchase_total_yen=None)
        self.revise(receipt, purchase_total_yen=None, reason="解除")
        self.assertIsNone(self.latest(receipt)["purchase_total_yen"])

    def test_revision_amount_boundaries_and_bad_values(self):
        receipt = self.receipt()
        for amount in (-1, 10000000, 1.5, "invalid", b"123"):
            with self.subTest(amount=amount):
                self.reject_revision(receipt, purchase_total_yen=amount)
        self.revise(receipt, purchase_total_yen=9999999)
        self.revise(receipt, purchase_total_yen=0, reason="訂正")

    def test_negative_fractional_missing_and_duplicate_versions_are_rejected(self):
        receipt = self.receipt()
        for number in (None, -1, 0, 0.5, 2, "invalid"):
            with self.subTest(number=number):
                self.reject_revision(receipt, revision_no=number, purchase_total_yen=100)
        self.revise(receipt, purchase_total_yen=100)
        self.reject_revision(receipt, revision_no=1, purchase_total_yen=200, reason="重複")
        self.reject_revision(receipt, revision_no=3, purchase_total_yen=200, reason="飛び番")

    def test_each_receipt_has_an_independent_version_sequence(self):
        first, second = self.receipt(), self.receipt()
        self.revise(first, purchase_total_yen=100)
        self.revise(second, supplier_id=self.a, supplier_name_snapshot="A商店")
        self.assertEqual((self.latest(first)["revision_no"], self.latest(second)["revision_no"]), (1, 1))

    def test_nonexistent_receipt_and_wrong_target_kinds_are_rejected(self):
        receipt = self.receipt()
        movements = self.create_non_receipt_movements(receipt)
        with self.subTest(target="missing"):
            values = self.latest(receipt)
            values["receipt_movement_id"] = 999999
            self.rejected(*self.revision_sql(values))
        for movement in movements:
            with self.subTest(kind=movement["kind"]):
                values = dict(receipt_movement_id=movement["id"], revision_no=0,
                              supplier_id=movement["supplier_id"], supplier_name_snapshot=movement["supplier"],
                              purchase_total_yen=movement["purchase_total_yen"], reason=None,
                              business_date=movement["business_date"], recorded_at=movement["recorded_at"])
                error = self.rejected(*self.revision_sql(values))
                self.assertEqual(str(error), "procurement target must be a receipt")

    def test_supplier_pair_and_identity_mismatch_are_rejected(self):
        receipt = self.receipt()
        for supplier, name in ((None, "A商店"), (self.a, None), (99999, "不明"),
                               (self.a, "B商店"), (self.b, "A商店")):
            with self.subTest(supplier=supplier, name=name):
                self.reject_revision(receipt, supplier_id=supplier, supplier_name_snapshot=name)

    def test_new_inactive_supplier_is_rejected_until_explicit_reactivation(self):
        receipt = self.receipt()
        with self.connection:
            self.connection.execute("UPDATE suppliers SET is_active=0 WHERE id=?", (self.a,))
        self.reject_revision(receipt, supplier_id=self.a, supplier_name_snapshot="A商店")
        with self.connection:
            self.connection.execute("UPDATE suppliers SET is_active=1 WHERE id=?", (self.a,))
        self.revise(receipt, supplier_id=self.a, supplier_name_snapshot="A商店")

    def test_renamed_and_inactive_supplier_snapshot_survives_amount_only_change(self):
        receipt = self.receipt("A商店")
        with self.connection:
            self.connection.execute("UPDATE suppliers SET name='改名A', is_active=0 WHERE id=?", (self.a,))
        self.revise(receipt, purchase_total_yen=12000)
        self.assertEqual(self.latest(receipt)["supplier_name_snapshot"], "A商店")
        self.reject_revision(receipt, supplier_name_snapshot="改名A", purchase_total_yen=11800, reason="金額")
        self.assertEqual(self.connection.execute("""SELECT supplier_name_snapshot
            FROM receipt_procurement_revisions WHERE receipt_movement_id=? AND revision_no=0
        """, (receipt,)).fetchone()[0], "A商店")

    def test_unchanged_or_reason_only_save_does_not_append(self):
        for supplier, amount in ((None, None), ("A商店", 0)):
            receipt = self.receipt(supplier, amount)
            with self.subTest(supplier=supplier, amount=amount):
                self.reject_revision(receipt, reason="理由だけ")

    def test_first_input_reason_optional_per_changed_field(self):
        receipt = self.receipt("A商店")
        self.revise(receipt, purchase_total_yen=100)
        receipt = self.receipt(amount=100)
        self.revise(receipt, supplier_id=self.a, supplier_name_snapshot="A商店")
        receipt = self.receipt()
        self.revise(receipt, purchase_total_yen=100)
        self.revise(receipt, supplier_id=self.a, supplier_name_snapshot="A商店")

    def test_correction_or_clear_of_either_field_requires_reason(self):
        for supplier, amount, changes in (
            ("A商店", None, dict(supplier_id=self.b, supplier_name_snapshot="B商店")),
            ("A商店", None, dict(supplier_id=None, supplier_name_snapshot=None)),
            (None, 0, dict(purchase_total_yen=1)),
            (None, 100, dict(purchase_total_yen=None)),
            (None, 100, dict(supplier_id=self.a, supplier_name_snapshot="A商店", purchase_total_yen=200)),
            ("A商店", None, dict(supplier_id=self.b, supplier_name_snapshot="B商店", purchase_total_yen=100)),
        ):
            with self.subTest(supplier=supplier, amount=amount, changes=changes):
                receipt = self.receipt(supplier, amount)
                self.reject_revision(receipt, **changes)
                self.revise(receipt, reason="確認して訂正", **changes)

    def test_reentry_after_clear_is_not_first_input(self):
        for changes in (dict(supplier_id=self.a, supplier_name_snapshot="A商店"),
                        dict(purchase_total_yen=0)):
            with self.subTest(changes=changes):
                receipt = self.receipt()
                self.revise(receipt, **changes)
                self.revise(receipt, supplier_id=None, supplier_name_snapshot=None,
                            purchase_total_yen=None, reason="解除")
                self.reject_revision(receipt, **changes)
                self.revise(receipt, reason="再登録", **changes)

    def test_reason_boundaries_and_invalid_text(self):
        receipt = self.receipt(amount=0)
        for reason in ("", " " * 2, "理" * 201, " 前", "後\u3000", "a\x00b",
                       "a\nb", "a\rb", "a\r\nb", "a\vb", "a\fb", "a\x85b",
                       "a\u2028b", "a\u2029b", b"bytes"):
            with self.subTest(reason=repr(reason)):
                self.reject_revision(receipt, purchase_total_yen=1, reason=reason)
        self.revise(receipt, purchase_total_yen=1, reason="一")
        self.revise(receipt, purchase_total_yen=2, reason="理" * 200)

    def test_optional_reason_is_preserved(self):
        receipt = self.receipt()
        self.revise(receipt, purchase_total_yen=12000, reason="後日確認")
        self.assertEqual(self.latest(receipt)["reason"], "後日確認")

    def test_history_update_and_delete_including_noop_update_are_rejected(self):
        receipt = self.receipt()
        self.revise(receipt, purchase_total_yen=100)
        for statement in ("UPDATE receipt_procurement_revisions SET reason=reason",
                          "UPDATE OR IGNORE receipt_procurement_revisions SET purchase_total_yen=200",
                          "DELETE FROM receipt_procurement_revisions"):
            self.rejected(statement)

    def test_replace_and_upsert_cannot_overwrite_any_version(self):
        receipt = self.receipt()
        self.revise(receipt, purchase_total_yen=100)
        self.assertEqual(self.connection.execute("PRAGMA recursive_triggers").fetchone()[0], 0)
        for number in (0, 1):
            values = self.revision_values(receipt, revision_no=number,
                                          purchase_total_yen=200, reason="上書き")
            for policy, suffix in (("OR REPLACE", ""), ("OR IGNORE", ""),
                                   ("", "ON CONFLICT(receipt_movement_id, revision_no) DO NOTHING"),
                                   ("", "ON CONFLICT(receipt_movement_id, revision_no) DO UPDATE SET reason=excluded.reason")):
                with self.subTest(number=number, policy=policy, suffix=suffix):
                    self.rejected(*self.revision_sql(values, policy=policy, suffix=suffix))

    def test_initial_cannot_be_replaced_through_original_receipt(self):
        receipt = self.receipt("A商店", 100)
        row = dict(self.connection.execute("SELECT * FROM stock_movements WHERE id=?", (receipt,)).fetchone())
        row["purchase_total_yen"] = 200
        columns = ", ".join(row)
        parameters = ", ".join("?" for _ in row)
        self.rejected(f"INSERT OR REPLACE INTO stock_movements ({columns}) VALUES ({parameters})",
                      tuple(row.values()))

    def test_cancelled_receipt_rejects_every_new_revision(self):
        receipt = self.receipt("A商店", 100)
        self.revise(receipt, purchase_total_yen=200, reason="訂正")
        self.store().cancel_receipt(receipt)
        self.reject_revision(receipt, purchase_total_yen=300, reason="取消後")
        self.reject_revision(receipt, supplier_id=None, supplier_name_snapshot=None, reason="解除")
        self.reject_revision(receipt, reason="同じ内容")
        self.assertEqual(self.latest(receipt)["purchase_total_yen"], 200)

    def test_rejected_cancellation_leaves_receipt_editable(self):
        receipt = self.receipt(amount=100)
        store = self.store()
        self.assertEqual(store.ship("A", 4).stock, 2)
        before = self.snapshot()
        with self.assertRaises(CancellationError) as caught:
            store.cancel_receipt(receipt)
        self.assertEqual(caught.exception.reason_code, "NEGATIVE_STOCK")
        self.assertEqual(self.snapshot(), before)
        self.revise(receipt, purchase_total_yen=200, reason="訂正")
        self.assertEqual(self.latest(receipt)["purchase_total_yen"], 200)

    def test_shipment_cancellation_cannot_overflow_stock(self):
        store = self.store()
        store.receive("A", 1, 0)
        store.ship("A", 2)
        shipment = store.list_stock_history(kind="shipment").items[0]
        self.assertEqual(store.receive("A", 0, MAX_INTEGER - 4).stock, MAX_INTEGER)
        before = self.snapshot()
        with self.assertRaises(CancellationError) as caught:
            store.cancel_shipment(shipment.id)
        self.assertEqual(caught.exception.reason_code, "INTEGER_OVERFLOW")
        self.assertEqual(self.snapshot(), before)

    def test_v2_uses_existing_api_for_both_valid_reversals(self):
        store = self.store()
        self.assertEqual(store.receive("A", 1, 0).stock, 6)
        receipt = self.connection.execute("SELECT id FROM stock_movements WHERE kind='receipt'").fetchone()[0]
        self.assertEqual(store.ship("A", 2).stock, 4)
        shipment = self.connection.execute("SELECT id FROM stock_movements WHERE kind='shipment'").fetchone()[0]
        self.assertEqual(store.cancel_shipment(shipment).stock, 6)
        self.assertEqual(store.cancel_receipt(receipt).stock, 0)
        reversals = [tuple(row) for row in self.connection.execute(
            "SELECT id, reversal_of_id, quantity_delta FROM stock_movements WHERE kind='reversal' ORDER BY id")]
        self.assertEqual([(target, delta) for _, target, delta in reversals], [(shipment, 2), (receipt, -6)])
        before = self.snapshot()
        for target, reason in ((receipt, "ALREADY_CANCELLED"), (reversals[-1][0], "REVERSAL")):
            with self.assertRaises(CancellationError) as caught:
                store.cancel_receipt(target)
            self.assertEqual(caught.exception.reason_code, reason)
        self.reject_revision(receipt, purchase_total_yen=100)
        self.assertEqual(self.latest(receipt)["revision_no"], 0)
        self.assertEqual(self.snapshot(), before)

    def test_procurement_changes_do_not_mutate_stock_product_versions_or_movements(self):
        receipt = self.receipt()
        before = self.snapshot()
        self.revise(receipt, supplier_id=self.a, supplier_name_snapshot="A商店", purchase_total_yen=100)
        self.revise(receipt, purchase_total_yen=200, reason="訂正")
        self.revise(receipt, supplier_id=None, supplier_name_snapshot=None, reason="解除")
        after = self.snapshot()
        for table in before.keys() - {"receipt_procurement_revisions"}:
            self.assertEqual(after[table], before[table], table)
        self.assertEqual(self.connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_saved_history_is_visible_after_reopening(self):
        receipt = self.receipt("A商店", 0)
        self.revise(receipt, purchase_total_yen=None, reason="未確定")
        before = self.snapshot()
        self.connection.close()
        self.connection = schema._connect(self.database, "ro")
        self.addCleanup(self.connection.close)
        self.assertEqual(schema.validate_schema(self.connection), 2)
        self.assertEqual(self.snapshot(), before)


class VersionedSchemaValidationTests(ProcurementFixture):
    def assert_rejected_without_writes(self, path):
        before = path.read_bytes()
        connection = schema._connect(path, "ro")
        try:
            with self.assertRaises(schema.SchemaError):
                schema.validate_schema(connection)
        finally:
            connection.close()
        self.assertEqual(path.read_bytes(), before)
        for opener in (schema.open_database, InventoryStore, HistoryReader, backup.validate_database):
            with self.subTest(opener=opener.__name__), patch("schema._connect", wraps=schema._connect) as connect:
                with self.assertRaises(schema.SchemaError):
                    opener(path)
                self.assertTrue(connect.call_args_list)
                self.assertTrue(all(call.args[1] == "ro" for call in connect.call_args_list))
                self.assertEqual(path.read_bytes(), before)

    def altered_schema(self, name, transform, filename):
        path = self.directory / filename
        connection = schema._connect(path, "rwc")
        try:
            with connection:
                for object_name, sql in schema.schema_definitions(2):
                    connection.execute(transform(sql) if object_name == name else sql)
                connection.execute("PRAGMA user_version=2")
        finally:
            connection.close()
        return path

    def test_v2_uses_identical_v1_base_definitions_and_columns(self):
        base = dict(schema.schema_definitions(1))
        v2 = dict(schema.schema_definitions(2))
        self.assertTrue(base.items() <= v2.items())
        actual = {row[1]: row[3] for row in schema._objects(self.connection)}
        for name, sql in v2.items():
            self.assertEqual(actual[name].strip(), sql.strip(), name)

    def test_every_missing_table_index_or_trigger_is_detected(self):
        objects = schema._objects(self.connection)
        for index, (kind, name, _, _) in enumerate(objects):
            with self.subTest(kind=kind, name=name):
                path = self.directory / f"missing-{index}.sqlite3"
                schema.create_v2_database(path)
                connection = schema._connect(path, "rw")
                try:
                    with connection:
                        connection.execute(f'DROP {kind.upper()} "{name}"')
                finally:
                    connection.close()
                self.assert_rejected_without_writes(path)

    def test_tampered_columns_checks_keys_and_triggers_are_detected(self):
        cases = (
            ("stock_movements_no_update", "BEFORE UPDATE", "AFTER UPDATE"),
            ("suppliers", "NOT NULL UNIQUE", "NOT NULL COLLATE NOCASE UNIQUE"),
            ("suppliers", "CHECK(id > 0)", "CHECK(id >= 0)"),
            ("receipt_procurement_revisions", "REFERENCES stock_movements(id)", ""),
            ("receipt_procurement_revisions", "REFERENCES suppliers(id)", ""),
            ("receipt_procurement_revisions", "revision_no INTEGER NOT NULL", "revision_no INTEGER"),
            ("receipt_procurement_revisions", "purchase_total_yen INTEGER", "purchase_total_yen REAL"),
            ("receipt_procurement_revisions", "BETWEEN 0 AND 9999999", "BETWEEN 0 AND 10000000"),
            ("receipt_procurement_revisions", "WITHOUT ROWID", ""),
            ("receipt_procurement_no_update", "BEGIN SELECT", "WHEN 0 BEGIN SELECT"),
            ("receipt_procurement_no_delete", "BEFORE DELETE", "AFTER DELETE"),
            ("stock_movements_procurement_initial", "NEW.kind = 'receipt'", "NEW.kind = 'shipment'"),
        )
        for index, (name, old, new) in enumerate(cases):
            with self.subTest(name=name, old=old):
                self.assertIn(old, dict(schema.schema_definitions(2))[name])
                path = self.altered_schema(name, lambda sql: sql.replace(old, new), f"altered-{index}.sqlite3")
                self.assert_rejected_without_writes(path)

    def test_nonconflicting_view_is_allowed_but_extra_table_is_rejected(self):
        with self.connection:
            self.connection.execute("CREATE VIEW supplier_names AS SELECT name FROM suppliers")
        self.assertEqual(schema.validate_schema(self.connection), 2)
        with self.connection:
            self.connection.execute("CREATE TABLE unexpected_table (id INTEGER)")
        self.assert_rejected_without_writes(self.database)

    def test_database_after_analyze_is_accepted(self):
        self.receipt("A商店", 100)
        before = self.snapshot()
        self.connection.execute("ANALYZE")
        with closing(schema._connect(self.database, "ro")) as reader:
            self.assertEqual(schema.validate_schema(reader), 2)
        self.assertEqual(self.snapshot(), before)

    def test_unique_index_named_like_a_trigger_is_rejected(self):
        self.assertEqual(schema.validate_schema(self.connection), 2)
        with self.connection:
            self.connection.execute("""CREATE UNIQUE INDEX receipt_procurement_no_update
                ON stock_movements(product_code)""")
        self.assert_rejected_without_writes(self.database)

    def test_extra_objects_are_rejected_even_when_their_names_already_exist(self):
        for statement, drop in (
            ("CREATE INDEX receipt_procurement_no_delete ON suppliers(is_active)",
             "DROP INDEX receipt_procurement_no_delete"),
            ("CREATE VIEW receipt_procurement_guard_insert AS SELECT * FROM suppliers",
             "DROP VIEW receipt_procurement_guard_insert"),
            ("CREATE TRIGGER unexpected_trigger AFTER INSERT ON suppliers BEGIN SELECT 1; END",
             "DROP TRIGGER unexpected_trigger"),
        ):
            with self.subTest(statement=statement):
                with self.connection:
                    self.connection.execute(statement)
                try:
                    self.assert_rejected_without_writes(self.database)
                finally:
                    with self.connection:
                        self.connection.execute(drop)
                self.assertEqual(schema.validate_schema(self.connection), 2)

    def test_same_named_trigger_on_wrong_table_is_rejected(self):
        path = self.altered_schema(
            "receipt_procurement_no_update",
            lambda sql: sql.replace("ON receipt_procurement_revisions", "ON suppliers"),
            "wrong-trigger-table.sqlite3",
        )
        self.assert_rejected_without_writes(path)

    def test_v1_still_accepts_nonconflicting_extra_index(self):
        path = self.directory / "v1-extra-index.sqlite3"
        connection = schema.open_database(path)
        try:
            with connection:
                connection.execute("CREATE INDEX other_product_name ON products(name)")
        finally:
            connection.close()
        connection = schema.open_database(path)
        self.addCleanup(connection.close)
        self.assertEqual(schema.validate_schema(connection), 1)

    def test_changed_string_literals_are_not_normalized_away(self):
        path = self.altered_schema("receipt_procurement_no_update",
                                   lambda sql: sql.replace("append-only", "APPEND-ONLY"), "literal.sqlite3")
        self.assert_rejected_without_writes(path)

    def test_v1_view_named_pragma_table_info_survives_startup_backup_and_restore(self):
        path = self.directory / "v1-view.sqlite3"
        with closing(InventoryStore(path)) as store:
            store.add_product("A", "商品", 6, 0)
            store.receive("A", 1, 0)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE VIEW pragma_table_info AS SELECT 1 AS marker")
        with closing(InventoryStore(path)) as store:
            self.assertEqual(store.get_product("A").stock, 6)
            self.assertEqual(schema.validate_schema(store._connection), 1)
        with closing(HistoryReader(path)) as reader:
            self.assertEqual(len(reader.list_stock_history(kind="receipt").items), 1)

        before = path.read_bytes()
        expected = backup.validate_database(path)
        manager = backup.BackupManager(path, self.directory / "backups", state_root=self.directory / "state")
        result = manager.run(manual=True)
        self.assertTrue(result.success, result.message)
        self.assertEqual(backup.validate_database(result.path), expected)
        restored = self.directory / "restored-v1.sqlite3"
        self.assertEqual(restore_database(result.path, restored), restored)
        self.assertEqual(backup.validate_database(restored), expected)
        with closing(sqlite3.connect(restored)) as connection:
            self.assertEqual(connection.execute("SELECT marker FROM pragma_table_info").fetchone(), (1,))
        self.assertEqual(path.read_bytes(), before)

    def test_invalid_v1_is_also_rejected_by_versioned_inspector(self):
        path = self.directory / "invalid-v1.sqlite3"
        connection = schema.open_database(path)
        with connection:
            connection.execute("DROP TRIGGER stock_movements_no_update")
        connection.close()
        self.assert_rejected_without_writes(path)

    def test_unknown_or_mislabeled_versions_are_rejected(self):
        for version in (0, 1, 3, 99):
            with self.subTest(version=version):
                with self.connection:
                    self.connection.execute(f"PRAGMA user_version={version}")
                self.assert_rejected_without_writes(self.database)

    def test_unknown_ddl_target_version_is_rejected(self):
        with self.assertRaises(schema.UnsupportedSchemaError):
            list(schema.schema_definitions(99))


if __name__ == "__main__":
    unittest.main()
