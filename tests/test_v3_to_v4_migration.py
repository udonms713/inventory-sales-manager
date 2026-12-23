"""Independent preservation checks on disposable v3/v4 files only."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import backup
import migrate_v3_to_v4 as migration
import schema
from inventory import InitialProduct, InventoryStore
from receipts import ReceiptStore
from suppliers import SupplierStore


WORKSPACE = Path(__file__).resolve().parents[1]


class V3ToV4MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-v3-v4-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.source = self.directory / "source-v3.sqlite3"
        self.target = self.directory / "new-v4.sqlite3"
        schema.create_v3_database(self.source)

    def seed(self):
        with closing(InventoryStore(self.source)) as store, closing(SupplierStore(self.source)) as suppliers, \
                closing(ReceiptStore(self.source)) as receipts:
            store.import_products((InitialProduct(2, "A", "ノート", 6, 1, 5),
                                   InitialProduct(3, "B", "赤ペン", 12, 1, 0)))
            supplier = suppliers.add_supplier("旧仕入先名")
            receipts.receive("A", bottles=10, supplier_id=supplier.id, purchase_total_yen=1000)
            receipt = store.list_stock_history(kind="receipt").items[0].id
            receipts.revise_procurement(receipt, expected_revision_no=0, purchase_total_yen=1200, reason="訂正")
            suppliers.rename_supplier(supplier.id, "新仕入先名")
            suppliers.deactivate_supplier(supplier.id)
            store.ship("A", 2, shipment_kind="SALE", sale_unit_price_yen=100)
            shipment = store.list_stock_history(kind="shipment").items[0].id
            store.confirm_sale_price(shipment, expected_revision_no=0, sale_unit_price_yen=150)
            store.confirm_sale_price(shipment, expected_revision_no=1, sale_unit_price_yen=180)
            store.cancel_shipment(shipment)
            store.cancel_receipt(receipt)
            store.update_product("A", "改名商品", 8, 2, sale_unit_price_yen=200)
            store.adjust_stock("A", 1, "OTHER", reason_text="棚卸確認")
            # Preserve sequence values even when they exceed every surviving ID.
            with store._connection:
                store._connection.execute("UPDATE sqlite_sequence SET seq=seq+100")

    def old_rows(self, path):
        result = {}
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
            for table, order in (("products", "code"), ("product_revisions", "id"), ("stock_movements", "id"),
                                 ("suppliers", "id"), ("shipment_revisions", "shipment_movement_id,revision_no"),
                                 ("receipt_procurement_revisions", "receipt_movement_id,revision_no"),
                                 ("sqlite_sequence", "name")):
                cursor = connection.execute(f"SELECT * FROM {table} ORDER BY {order}")
                result[table] = (tuple(item[0] for item in cursor.description), cursor.fetchall())
        return result

    def assert_source_unchanged(self, before):
        self.assertEqual(self.source.read_bytes(), before)
        with closing(schema._connect(self.source, "ro")) as connection:
            self.assertEqual(schema.validate_schema(connection), 3)

    def test_populated_migration_preserves_every_old_value_id_version_and_sequence(self):
        self.seed()
        rows, before = self.old_rows(self.source), self.source.read_bytes()
        connects = []
        original = schema._connect

        def connect(path, mode):
            connects.append((Path(path).resolve(), mode))
            return original(path, mode)

        with patch("schema._connect", side_effect=connect):
            self.assertEqual(migration.migrate_v3_to_v4(self.source, self.target), self.target)
        self.assertTrue(all(mode == "ro" for path, mode in connects if path == self.source))
        self.assert_source_unchanged(before)
        with closing(sqlite3.connect(self.target)) as target:
            for table, (columns, expected) in rows.items():
                order = {"products": "code", "suppliers": "id", "product_revisions": "id",
                         "stock_movements": "id", "shipment_revisions": "shipment_movement_id,revision_no",
                         "receipt_procurement_revisions": "receipt_movement_id,revision_no", "sqlite_sequence": "name"}[table]
                actual = target.execute(f"SELECT {','.join(columns)} FROM {table} ORDER BY {order}").fetchall()
                self.assertEqual(actual, expected, table)
            self.assertEqual(target.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(target.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(target.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(target.execute("SELECT DISTINCT is_active FROM products").fetchall(), [(1,)])
            self.assertEqual(target.execute("SELECT DISTINCT is_active FROM product_revisions").fetchall(), [(1,)])
        with closing(InventoryStore(self.target)) as store:
            store.receive("A", bottles=1)
            self.assertGreater(store.list_stock_history().items[0].id, dict(rows["sqlite_sequence"][1])["stock_movements"])

    def test_empty_v3_migrates_without_fabricating_data(self):
        before = self.source.read_bytes()
        migration.migrate_v3_to_v4(self.source, self.target)
        self.assert_source_unchanged(before)
        with closing(schema._connect(self.target, "ro")) as target:
            for table in migration.TABLES:
                self.assertEqual(target.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_normal_explicit_view_and_additional_index_are_preserved(self):
        self.seed()
        with closing(schema._connect(self.source, "rw")) as connection, connection:
            connection.execute("CREATE VIEW product_names AS SELECT code, name FROM products")
            connection.execute("CREATE INDEX product_names_lookup ON products(name)")
        before = self.source.read_bytes()
        migration.migrate_v3_to_v4(self.source, self.target)
        self.assert_source_unchanged(before)
        with closing(schema._connect(self.target, "ro")) as connection:
            self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM product_names ORDER BY code")],
                             [("A", "改名商品"), ("B", "赤ペン")])
            self.assertIsNotNone(connection.execute("SELECT 1 FROM sqlite_master WHERE name='product_names_lookup'").fetchone())

    def test_ambiguous_or_volatile_views_are_refused_without_discarding_them(self):
        for select in ("SELECT * FROM products", "SELECT random() AS value", "SELECT CURRENT_TIMESTAMP AS value"):
            with self.subTest(select=select):
                with closing(schema._connect(self.source, "rw")) as connection, connection:
                    connection.execute("CREATE VIEW extra AS " + select)
                before = self.source.read_bytes()
                with self.assertRaises(schema.SchemaError):
                    migration.migrate_v3_to_v4(self.source, self.target)
                self.assert_source_unchanged(before)
                self.assertFalse(self.target.exists())
                with closing(schema._connect(self.source, "rw")) as connection, connection:
                    connection.execute("DROP VIEW extra")

    def test_incorrect_cancellation_is_rejected_even_when_stock_and_foreign_keys_match(self):
        with closing(InventoryStore(self.source)) as store:
            store.add_product("A", "商品", 6, 0)
            store.receive("A", bottles=10)
            receipt = store.list_stock_history(kind="receipt").items[0].id
            with store._connection as connection:
                connection.execute("UPDATE products SET stock=8 WHERE code='A'")
                connection.execute("""INSERT INTO stock_movements
                    (product_code,product_revision_id,kind,quantity_delta,business_date,recorded_at,reversal_of_id)
                    SELECT product_code,product_revision_id,'reversal',-2,business_date,recorded_at,id
                    FROM stock_movements WHERE id=?""", (receipt,))
        before = self.source.read_bytes()
        with self.assertRaisesRegex(schema.SchemaError, "取消履歴"):
            migration.migrate_v3_to_v4(self.source, self.target)
        self.assert_source_unchanged(before)
        self.assertFalse(self.target.exists())

    def test_failure_during_copy_and_verification_never_publishes_a_target(self):
        self.seed()
        for name in ("_copy_data", "_verify_migration"):
            before = self.source.read_bytes()
            with patch.object(migration, name, side_effect=sqlite3.OperationalError("injected failure")):
                with self.assertRaises(sqlite3.Error):
                    migration.migrate_v3_to_v4(self.source, self.target)
            self.assert_source_unchanged(before)
            self.assertFalse(self.target.exists())
            self.assertEqual(list(self.directory.glob(".v4-migration-*")), [])

    def test_destination_content_mismatch_is_detected_independently(self):
        self.seed()
        original = migration._copy_data

        def corrupt(source, target):
            original(source, target)
            target.execute("UPDATE suppliers SET name='wrong' WHERE id=1")

        before = self.source.read_bytes()
        with patch.object(migration, "_copy_data", side_effect=corrupt):
            with self.assertRaisesRegex(schema.SchemaError, "suppliers"):
                migration.migrate_v3_to_v4(self.source, self.target)
        self.assert_source_unchanged(before)
        self.assertFalse(self.target.exists())

    def test_existing_destination_relative_path_and_source_aliases_are_refused(self):
        before = self.source.read_bytes()
        self.target.write_bytes(b"existing user file")
        with self.assertRaises(ValueError):
            migration.migrate_v3_to_v4(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), b"existing user file")
        with self.assertRaises(ValueError):
            migration.migrate_v3_to_v4(self.source, Path("relative.sqlite3"))
        with self.assertRaises(schema.SchemaError):
            migration.migrate_v3_to_v4(self.source, self.source)
        with self.assertRaises(schema.SchemaError):
            migration.migrate_v3_to_v4(self.source, Path(str(self.source) + "-wal"))
        self.assert_source_unchanged(before)

    def test_destination_sidecars_are_refused_before_opening_any_database(self):
        Path(str(self.target) + "-journal").write_bytes(b"owned test sidecar")
        with patch("schema._connect", side_effect=AssertionError("must not connect")):
            with self.assertRaises(ValueError):
                migration.migrate_v3_to_v4(self.source, self.target)
        self.assertFalse(self.target.exists())

    def test_source_sidecars_are_refused_before_opening_any_database(self):
        Path(str(self.source) + "-wal").write_bytes(b"owned test sidecar")
        with patch("schema._connect", side_effect=AssertionError("must not connect")):
            with self.assertRaises(schema.MigrationRequiredError):
                migration.migrate_v3_to_v4(self.source, self.target)
        self.assertFalse(self.target.exists())

    def test_wrong_source_versions_are_refused_and_unchanged(self):
        for version in (1, 2, 4):
            source = self.directory / f"new-version-{version}.sqlite3"
            if version == 1:
                with closing(InventoryStore(source)):
                    pass
            else:
                getattr(schema, f"create_v{version}_database")(source)
            before = source.read_bytes()
            with self.assertRaises(schema.UnsupportedSchemaError):
                migration.migrate_v3_to_v4(source, self.target)
            self.assertEqual(source.read_bytes(), before)
            self.assertFalse(self.target.exists())

    def test_publication_race_never_overwrites_an_existing_file(self):
        original = migration._publish_no_replace

        def race(staged, target):
            target.write_bytes(b"created by another actor")
            original(staged, target)

        before = self.source.read_bytes()
        with patch.object(migration, "_publish_no_replace", side_effect=race):
            with self.assertRaises(ValueError):
                migration.migrate_v3_to_v4(self.source, self.target)
        self.assert_source_unchanged(before)
        self.assertEqual(self.target.read_bytes(), b"created by another actor")

    def test_old_versions_keep_their_original_stock_and_cancellation_contracts(self):
        for version in (1, 2, 3):
            path = self.directory / f"old-contract-{version}.sqlite3"
            if version > 1:
                getattr(schema, f"create_v{version}_database")(path)
            with closing(InventoryStore(path)) as store:
                store.add_product("A", "旧商品", 6, 1)
                store.receive("A", bottles=10)
                receipt = store.list_stock_history(kind="receipt").items[0].id
                store.ship("A", 2, **({"shipment_kind": "SALE"} if version == 3 else {}))
                shipment = store.list_stock_history(kind="shipment").items[0].id
                store.cancel_shipment(shipment)
                store.cancel_receipt(receipt)
                self.assertEqual(store.get_product("A").stock, 0)
                self.assertEqual(schema.validate_schema(store._connection), version)
                self.assertNotIn("is_active", [row[1] for row in store._connection.execute("PRAGMA table_info(products)")])
                self.assertEqual(backup.validate_database(path)["version"], version)

    def test_cli_requires_explicit_source_and_target(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit) as caught:
            migration.main([])
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(migration.main(["--source", str(self.source), "--target", str(self.target)]), 0)
        self.assertTrue(self.target.exists())

    def test_extra_object_name_conflicting_with_v4_is_refused(self):
        with closing(schema._connect(self.source, "rw")) as connection, connection:
            connection.execute("CREATE VIEW products_guard_delete AS SELECT code FROM products")
        before = self.source.read_bytes()
        with self.assertRaisesRegex(schema.SchemaError, "衝突"):
            migration.migrate_v3_to_v4(self.source, self.target)
        self.assert_source_unchanged(before)
        self.assertFalse(self.target.exists())

    def test_late_copy_failure_rolls_back_private_data_and_preserves_source(self):
        self.seed()
        original = migration._copy_data

        def fail_late(source, target):
            original(source, target)
            raise sqlite3.OperationalError("failure after all copied rows")

        before = self.source.read_bytes()
        with patch.object(migration, "_copy_data", side_effect=fail_late):
            with self.assertRaises(sqlite3.Error):
                migration.migrate_v3_to_v4(self.source, self.target)
        self.assert_source_unchanged(before)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.directory.glob(".v4-migration-*")), [])

    def test_invalid_record_order_and_reversal_of_reversal_are_refused(self):
        for invalid in ("order", "reversal"):
            source = self.directory / f"bad-{invalid}.sqlite3"
            schema.create_v3_database(source)
            with closing(InventoryStore(source)) as store:
                store.add_product("A", "商品", 1, 0)
                store.receive("A", bottles=10)
                receipt = store.list_stock_history(kind="receipt").items[0].id
                store.cancel_receipt(receipt)
                reversal = store.list_stock_history(kind="reversal").items[0].id
                with store._connection as connection:
                    if invalid == "reversal":
                        connection.execute("UPDATE products SET stock=10 WHERE code='A'")
                        target, identifier = reversal, None
                        delta = 10
                    else:
                        # A positive but older unused ID with a valid FK target.
                        connection.execute("""INSERT INTO stock_movements
                            (id,product_code,product_revision_id,kind,quantity_delta,business_date,recorded_at,
                             receive_cases,receive_bottles,case_size_at_receipt)
                            SELECT 100,product_code,product_revision_id,'receipt',10,business_date,recorded_at,
                                   0,10,1 FROM stock_movements WHERE id=?""", (receipt,))
                        target, identifier, delta = 100, 50, -10
                    connection.execute("""INSERT INTO stock_movements
                        (id,product_code,product_revision_id,kind,quantity_delta,business_date,recorded_at,reversal_of_id)
                        SELECT ?,product_code,product_revision_id,'reversal',?,business_date,recorded_at,?
                        FROM stock_movements WHERE id=?""", (identifier, delta, target, receipt))
            before = source.read_bytes()
            with self.assertRaisesRegex(schema.SchemaError, "取消履歴"):
                migration.migrate_v3_to_v4(source, self.target)
            self.assertEqual(source.read_bytes(), before)
            self.assertFalse(self.target.exists())

    def test_opening_cancellation_with_pending_later_movement_is_refused(self):
        with closing(InventoryStore(self.source)) as store:
            store.import_products((InitialProduct(2, "A", "商品", 1, 0, 5),))
            opening = store.list_stock_history(kind="opening").items[0].id
            store.receive("A", bottles=1)
            with store._connection as connection:
                connection.execute("UPDATE products SET stock=1 WHERE code='A'")
                connection.execute("""INSERT INTO stock_movements
                    (product_code,product_revision_id,kind,quantity_delta,business_date,recorded_at,reversal_of_id)
                    SELECT product_code,product_revision_id,'reversal',-quantity_delta,business_date,recorded_at,id
                    FROM stock_movements WHERE id=?""", (opening,))
        before = self.source.read_bytes()
        with self.assertRaisesRegex(schema.SchemaError, "取消履歴"):
            migration.migrate_v3_to_v4(self.source, self.target)
        self.assert_source_unchanged(before)
        self.assertFalse(self.target.exists())
