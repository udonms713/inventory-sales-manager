"""v3 acceptance on newly created disposable files; never open a business DB."""

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import backup
import schema
import migrate_v2_to_v3 as migration
from inventory import ConflictError, HistoryReader, InitialProduct, InventoryStore, MAX_INTEGER, ValidationError
from receipts import ReceiptStore
from suppliers import SupplierStore
from csv_import import read_product_csv
from restore_backup import restore_database


WORKSPACE = Path(__file__).resolve().parents[1]


class V3SchemaTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-sales-schema-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "explicit-v3.sqlite3"

    def seed_v2(self):
        schema.create_v2_database(self.database)
        with closing(InventoryStore(self.database)) as store:
            store.add_product("A", "ノート", 6, 2)
            store.add_product("B", "赤ペン", 12, 1)
            store.receive("A", bottles=10)
            store.ship("A", 2)

    def test_explicit_creation_and_reopening_without_changes(self):
        schema.create_v3_database(self.database)
        before = self.database.read_bytes()
        with closing(schema.open_database(self.database)) as connection:
            self.assertEqual(schema.validate_schema(connection), 3)
        self.assertEqual(self.database.read_bytes(), before)

    def test_creation_refuses_existing_or_relative_path(self):
        schema.create_v3_database(self.database)
        before = self.database.read_bytes()
        with self.assertRaises(FileExistsError):
            schema.create_v3_database(self.database)
        with self.assertRaises(schema.SchemaError):
            schema.create_v3_database(Path("relative-v3.sqlite3"))
        self.assertEqual(self.database.read_bytes(), before)

    def test_migration_preserves_all_old_columns_and_unknown_shipments(self):
        self.seed_v2()
        destination = self.directory / "before-v2.sqlite3"
        migration.migrate_v2_to_v3(self.database, destination)
        with closing(schema._connect(self.database, "ro")) as connection, \
                closing(schema._connect(destination, "ro")) as saved:
            connection.execute("BEGIN")
            migration._verify_migration(connection, saved)
            self.assertEqual(schema.validate_schema(connection), 3)
            self.assertEqual(schema.validate_schema(saved), 2)
            self.assertEqual(connection.execute("SELECT count(*) FROM products").fetchone()[0], 2)
            self.assertFalse(connection.execute("SELECT * FROM shipment_revisions").fetchall())
            self.assertEqual(connection.execute("SELECT stock FROM products WHERE code='A'").fetchone()[0], 8)

    def test_migration_independently_preserves_populated_v2_data_and_sequences(self):
        schema.create_v2_database(self.database)
        with closing(InventoryStore(self.database)) as store, \
                closing(SupplierStore(self.database)) as suppliers, \
                closing(ReceiptStore(self.database)) as receipts:
            store.add_product("A", "ノート", 6, 2)
            store.add_product("B", "赤ペン", 12, 1)
            first = suppliers.add_supplier("改名前の雑貨")
            second = suppliers.add_supplier("別の雑貨")
            receipts.receive("A", cases=2, bottles=1, supplier_id=first.id, purchase_total_yen=1200)
            receipt_id = store.list_stock_history(kind="receipt").items[0].id
            store.update_product("A", "ノート・改名", 8, 3)
            suppliers.rename_supplier(first.id, "改名後の雑貨")
            receipts.receive("A", bottles=4, supplier_id=first.id, purchase_total_yen=0)
            cancelled_receipt = store.list_stock_history(kind="receipt").items[0].id
            suppliers.deactivate_supplier(first.id)
            receipts.revise_procurement(receipt_id, expected_revision_no=0,
                                        purchase_total_yen=1250, reason="金額訂正")
            receipts.revise_procurement(receipt_id, expected_revision_no=1,
                                        supplier_id=second.id, purchase_total_yen=1400, reason="伝票再確認")
            receipts.receive("B", bottles=20, supplier_id=second.id)
            store.ship("A", 2)
            cancelled_shipment = store.list_stock_history(kind="shipment").items[0].id
            store.cancel_shipment(cancelled_shipment)
            store.cancel_receipt(cancelled_receipt)
            store.adjust_stock("B", 3, "OTHER")
            store.update_product("B", "赤ペン・改名", 12, 4)

        # The test owns the pre-migration rows, including every old column.
        # No migration verifier, backup digest or production snapshot helper is used.
        orders = {"products": "code", "product_revisions": "id", "stock_movements": "id",
                  "suppliers": "id", "receipt_procurement_revisions": "receipt_movement_id, revision_no",
                  "sqlite_sequence": "name"}

        def rows(connection, table):
            cursor = connection.execute(f'SELECT * FROM "{table}" ORDER BY {orders[table]}')
            columns = [column[0] for column in cursor.description]
            return [dict(zip(columns, row)) for row in cursor]

        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as connection:
            before = {table: rows(connection, table) for table in orders}
        self.assertEqual([(row["code"], row["stock"]) for row in before["products"]], [("A", 13), ("B", 23)])
        self.assertEqual([(row["name"], row["is_active"]) for row in before["suppliers"]],
                         [("改名後の雑貨", 0), ("別の雑貨", 1)])
        revisions = [row for row in before["receipt_procurement_revisions"]
                     if row["receipt_movement_id"] == receipt_id]
        self.assertEqual([row["revision_no"] for row in revisions], [0, 1, 2])
        self.assertEqual([row["supplier_name_snapshot"] for row in revisions],
                         ["改名前の雑貨", "改名前の雑貨", "別の雑貨"])
        renamed_receipt = next(row for row in before["receipt_procurement_revisions"]
                               if row["receipt_movement_id"] == cancelled_receipt)
        self.assertEqual((renamed_receipt["supplier_name_snapshot"], renamed_receipt["purchase_total_yen"]),
                         ("改名後の雑貨", 0))
        self.assertEqual({row["reversal_of_id"] for row in before["stock_movements"] if row["kind"] == "reversal"},
                         {cancelled_receipt, cancelled_shipment})
        sequences = {row["name"]: row["seq"] for row in before["sqlite_sequence"]}
        self.assertEqual(set(sequences), {"product_revisions", "stock_movements", "suppliers"})
        self.assertTrue(all(value > 1 for value in sequences.values()))

        destination = self.directory / "populated-before-v2.sqlite3"
        migration.migrate_v2_to_v3(self.database, destination)
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as connection, \
                closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as saved:
            for table in orders:
                with self.subTest(table=table):
                    after = rows(connection, table)
                    if table in ("products", "product_revisions"):
                        self.assertTrue(after)
                        for row in after:
                            self.assertIsNone(row.pop("sale_unit_price_yen"))
                    self.assertEqual(after, before[table])
                    self.assertEqual(rows(saved, table), before[table])
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(saved.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT * FROM shipment_revisions").fetchall(), [])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

        with closing(InventoryStore(self.database)) as store, closing(SupplierStore(self.database)) as suppliers:
            for row in before["stock_movements"]:
                if row["kind"] == "shipment":
                    self.assertIsNone(store.get_stock_history(row["id"]).shipment_kind)
            self.assertEqual(store.list_stock_history(pending_sales_only=True).items, ())
            self.assertEqual(suppliers.add_supplier("移行後の雑貨").id, sequences["suppliers"] + 1)
            store.update_product("A", "移行後の商品", 8, 3)
            self.assertEqual(store.list_product_history("A").items[0].id, sequences["product_revisions"] + 1)
            store.receive("B", bottles=1)
            self.assertEqual(store.list_stock_history().items[0].id, sequences["stock_movements"] + 1)

    def test_failed_ddl_rolls_back_and_preserves_verified_v2_backup(self):
        self.seed_v2()
        before = self.database.read_bytes()
        original = migration._add_sales

        def fail(connection):
            original(connection)
            raise RuntimeError("injected after DDL")

        destination = self.directory / "failed-before-v2.sqlite3"
        with patch.object(migration, "_add_sales", side_effect=fail):
            with self.assertRaises(RuntimeError):
                migration.migrate_v2_to_v3(self.database, destination)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(backup.validate_database(destination)["version"], 2)

    def test_failed_final_verification_rolls_back_version_and_ddl(self):
        self.seed_v2()
        before = self.database.read_bytes()
        with patch.object(migration, "_verify_migration", side_effect=schema.SchemaError("injected")):
            with self.assertRaises(schema.SchemaError):
                migration.migrate_v2_to_v3(self.database, self.directory / "verified-v2.sqlite3")
        self.assertEqual(self.database.read_bytes(), before)

    def test_migration_refuses_existing_backup_and_non_v2(self):
        self.seed_v2()
        destination = self.directory / "occupied.txt"
        destination.write_text("keep", encoding="utf-8")
        before = self.database.read_bytes()
        with self.assertRaises((FileExistsError, ValueError)):
            migration.migrate_v2_to_v3(self.database, destination)
        self.assertEqual(destination.read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.database.read_bytes(), before)
        migration.migrate_v2_to_v3(self.database, self.directory / "first-v2.sqlite3")
        with self.assertRaises(schema.SchemaError):
            migration.migrate_v2_to_v3(self.database, self.directory / "second-v2.sqlite3")

    def test_v3_backup_restore_includes_new_table_and_columns(self):
        schema.create_v3_database(self.database)
        expected = backup.validate_database(self.database)
        restored = self.directory / "restored-v3.sqlite3"
        restore_database(self.database, restored)
        self.assertEqual(backup.validate_database(restored), expected)

    def test_missing_v3_trigger_is_rejected(self):
        schema.create_v3_database(self.database)
        with closing(schema._connect(self.database, "rw")) as connection:
            connection.execute("DROP TRIGGER shipment_revisions_guard_insert")
            with self.assertRaises(schema.SchemaError):
                schema.validate_schema(connection)


class V3SalesTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-sales-api-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "explicit-v3.sqlite3"
        schema.create_v3_database(self.database)
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("A", "ノート", 6, 2, sale_unit_price_yen=150)
        self.store.add_product("B", "赤ペン", 12, 1)
        self.store.receive("A", bottles=1000)

    def snapshot(self):
        return {name: [tuple(row) for row in self.store._connection.execute(f'SELECT * FROM "{name}"')]
                for kind, name, _, _ in schema._objects(self.store._connection) if kind == "table"}

    def ship(self, price=None, kind="SALE", quantity=2, reason=None, day=None):
        def save():
            self.store.ship("A", quantity, shipment_kind=kind, sale_unit_price_yen=price, other_reason=reason)
        if day:
            with patch("schema.current_timestamps", return_value=(day, day + "T01:00:00Z")):
                save()
        else:
            save()
        return self.store.list_stock_history(kind="shipment").items[0]

    def test_product_null_zero_change_clear_and_history_snapshots(self):
        zero = self.store.add_product("ZERO", "0円商品", 1, 0, sale_unit_price_yen=0)
        self.assertEqual(zero.sale_unit_price_yen, 0)
        product = self.store.add_product("C", "商品", 1, 0)
        self.assertIsNone(product.sale_unit_price_yen)
        for price in (0, 200, None):
            product = self.store.update_product("C", "商品", 1, 0, expected_product=product,
                                                sale_unit_price_yen=price)
            self.assertEqual(product.sale_unit_price_yen, price)
            self.assertEqual(self.store.list_product_history("C").items[0].after.sale_unit_price_yen, price)
        histories = self.store.list_product_history("C").items
        self.assertEqual([item.after.sale_unit_price_yen for item in histories], [None, 200, 0, None])
        self.assertEqual(histories[0].before.sale_unit_price_yen, 200)
        old = self.store.get_product("A")
        self.store.update_product("A", old.name, 6, 2, sale_unit_price_yen=160)
        with self.assertRaises(ConflictError):
            self.store.update_product("A", old.name, 6, 2, expected_product=old, sale_unit_price_yen=170)

    def test_invalid_prices_preserve_every_table(self):
        for price in (-1, True, "１", "1.5", "abc", "9" * 5000, MAX_INTEGER + 1):
            with self.subTest(price=repr(price)[:25]):
                before = self.snapshot()
                with self.assertRaisesRegex(ValidationError, "販売単価"):
                    self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=price)
                self.assertEqual(self.snapshot(), before)

    def test_three_categories_and_reserved_column_and_optional_reason(self):
        sale = self.ship(0)
        restock = self.ship(kind="VENDING_RESTOCK")
        other = self.ship(kind="OTHER", reason=" 店内展示 ")
        self.assertEqual((sale.shipment_kind, sale.sale_unit_price_yen), ("SALE", 0))
        self.assertEqual(restock.shipment_kind, "VENDING_RESTOCK")
        self.assertEqual(other.other_reason, "店内展示")
        self.assertEqual(self.store.get_product("A").stock, 994)
        self.assertTrue(all(row[0] is None for row in self.store._connection.execute(
            "SELECT sale_unit_price_yen FROM stock_movements")))
        self.assertEqual(self.store.get_product("A").sale_unit_price_yen, 150)
        self.assertEqual(self.store.sales_summary()["total_yen"], 0)
        self.assertEqual(self.store.sales_summary()["pending_count"], 0)

    def test_explicit_category_and_non_sale_fields_are_validated_without_writes(self):
        for fields in ({}, {"shipment_kind": "bad"},
                       {"shipment_kind": "VENDING_RESTOCK", "sale_unit_price_yen": 0},
                       {"shipment_kind": "SALE", "other_reason": "誤入力"},
                       {"shipment_kind": "OTHER", "other_reason": "A\0B"},
                       {"shipment_kind": "OTHER", "other_reason": "あ" * 201}):
            with self.subTest(fields=repr(fields)[:60]):
                before = self.snapshot()
                with self.assertRaises(ValidationError):
                    self.store.ship("A", 1, **fields)
                self.assertEqual(self.snapshot(), before)

    def test_confirmation_appends_only_target_and_preserves_inventory_original_and_other_sales(self):
        target = self.ship()
        other = self.ship(80)
        before = self.snapshot()
        confirmed = self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=0)
        after = self.snapshot()
        for table in before.keys() - {"shipment_revisions"}:
            self.assertEqual(after[table], before[table], table)
        self.assertEqual(confirmed.sale_unit_price_yen, 0)
        self.assertEqual(confirmed.shipment_revision_no, 1)
        self.assertEqual([row for row in after["shipment_revisions"] if row[0] == other.id],
                         [row for row in before["shipment_revisions"] if row[0] == other.id])
        self.assertEqual(len(after["shipment_revisions"]), len(before["shipment_revisions"]) + 1)
        self.assertEqual(self.store.sales_summary()["pending_count"], 0)

    def test_confirmed_price_changes_append_only_target_and_keep_same_price_without_new_revision(self):
        target = self.ship(150, quantity=1)
        other = self.ship(80)
        before = self.snapshot()
        for price, revision in ((180, 1), (200, 2), (200, 2), (0, 3), (100, 4)):
            with self.subTest(price=price, revision=revision):
                previous = self.snapshot()
                expected = self.store.get_stock_history(target.id).shipment_revision_no
                updated = self.store.confirm_sale_price(
                    target.id, expected_revision_no=expected, sale_unit_price_yen=price)
                after = self.snapshot()
                self.assertEqual((updated.sale_unit_price_yen, updated.shipment_revision_no), (price, revision))
                for table in before.keys() - {"shipment_revisions"}:
                    self.assertEqual(after[table], before[table], table)
                self.assertEqual([row for row in after["shipment_revisions"] if row[0] == other.id],
                                 [row for row in before["shipment_revisions"] if row[0] == other.id])
                for row in previous["shipment_revisions"]:
                    self.assertIn(row, after["shipment_revisions"])
                if expected == revision:
                    self.assertEqual(after, previous)
                self.assertEqual(self.store.sales_summary()["total_yen"], price + 160)
                with closing(HistoryReader(self.database)) as reader:
                    self.assertEqual(reader.get_stock_history(target.id), updated)
        rows = self.store._connection.execute("""SELECT revision_no, sale_unit_price_yen
            FROM shipment_revisions WHERE shipment_movement_id = ? ORDER BY revision_no""", (target.id,))
        self.assertEqual([tuple(row) for row in rows], [(0, 150), (1, 180), (2, 200), (3, 0), (4, 100)])

    def test_pending_confirmation_then_price_change_uses_original_sale_month(self):
        target = self.ship(quantity=1, day="2026-10-31")
        self.ship(50, quantity=1, day="2026-11-01")
        before = self.snapshot()
        for revision, price in enumerate((150, 180, 200), 1):
            with patch("schema.current_timestamps", return_value=("2026-11-14", "2026-11-14T00:00:00Z")):
                updated = self.store.confirm_sale_price(
                    target.id, expected_revision_no=revision - 1, sale_unit_price_yen=price)
            self.assertEqual(updated.shipment_revision_no, revision)
            self.assertEqual(self.store.sales_summary("2026-10")["total_yen"], price)
            self.assertEqual(self.store.sales_summary("2026-11")["total_yen"], 50)
            for table in before.keys() - {"shipment_revisions"}:
                self.assertEqual(self.snapshot()[table], before[table], table)
        self.store.cancel_shipment(target.id)
        self.assertEqual(self.store.sales_summary("2026-10")["total_yen"], 0)

    def test_confirmed_price_change_rejects_invalid_prices_stale_versions_and_cancelled_sales(self):
        target = self.ship(0)
        for price in (None, "", -1, True, "１", "1.5", "abc", "9" * 5000, MAX_INTEGER + 1):
            with self.subTest(price=repr(price)[:25]):
                before = self.snapshot()
                with self.assertRaises(ValidationError):
                    self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=price)
                self.assertEqual(self.snapshot(), before)
        self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=100)
        for price in (100, 200):
            before = self.snapshot()
            with self.assertRaises(ConflictError):
                self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=price)
            self.assertEqual(self.snapshot(), before)
        self.store.cancel_shipment(target.id)
        before = self.snapshot()
        with self.assertRaises(ValidationError):
            self.store.confirm_sale_price(target.id, expected_revision_no=1, sale_unit_price_yen=200)
        self.assertEqual(self.snapshot(), before)

    def test_database_allows_sequential_price_changes_and_rejects_invalid_revisions(self):
        target = self.ship(150)
        for revision, price in ((1, 180), (2, 200)):
            with self.store._connection:
                self.store._connection.execute("""INSERT INTO shipment_revisions
                    VALUES (?, ?, 'SALE', ?, NULL, '2026-11-14T00:00:00Z')""", (target.id, revision, price))
        for revision, kind, price in ((2, 'SALE', 250), (4, 'SALE', 250), (3, 'SALE', None),
                                      (3, 'SALE', 200), (3, 'OTHER', None)):
            before = self.snapshot()
            with self.subTest(revision=revision, kind=kind, price=price), self.assertRaises(sqlite3.IntegrityError):
                with self.store._connection:
                    self.store._connection.execute("""INSERT INTO shipment_revisions
                        VALUES (?, ?, ?, ?, NULL, '2026-11-14T00:00:00Z')""", (target.id, revision, kind, price))
            self.assertEqual(self.snapshot(), before)

    def test_confirmed_price_changes_roll_back_insert_ignore_and_commit_failures(self):
        target = self.ship(150)
        self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=180)
        before = self.snapshot()
        for outcome in ("ABORT, 'injected change failure'", "IGNORE"):
            with self.subTest(outcome=outcome):
                self.store._connection.execute(f"""CREATE TEMP TRIGGER reject_price_change
                    BEFORE INSERT ON shipment_revisions BEGIN SELECT RAISE({outcome}); END""")
                try:
                    with self.assertRaises(sqlite3.IntegrityError):
                        self.store.confirm_sale_price(target.id, expected_revision_no=1, sale_unit_price_yen=200)
                finally:
                    self.store._connection.execute("DROP TRIGGER reject_price_change")
                self.assertEqual(self.snapshot(), before)
                self.assertFalse(self.store._connection.in_transaction)
        commits = []

        def deny_commit(action, argument, *_args):
            if action == sqlite3.SQLITE_TRANSACTION and argument == "COMMIT":
                commits.append(argument)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.store._connection.set_authorizer(deny_commit)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                self.store.confirm_sale_price(target.id, expected_revision_no=1, sale_unit_price_yen=200)
        finally:
            self.store._connection.set_authorizer(None)
        self.assertEqual(commits, ["COMMIT"])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.store._connection.in_transaction)

    def test_two_connections_cannot_change_the_same_confirmed_revision_twice(self):
        target = self.ship(150)
        self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=180)
        before = self.snapshot()
        barrier = Barrier(2)

        def change(price):
            with closing(InventoryStore(self.database)) as writer:
                barrier.wait(timeout=10)
                try:
                    writer.confirm_sale_price(target.id, expected_revision_no=1, sale_unit_price_yen=price)
                    return "saved"
                except ConflictError:
                    return "conflict"

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(change, (200, 300)))
        self.assertCountEqual(results, ["saved", "conflict"])
        self.assertEqual(self.store.get_stock_history(target.id).shipment_revision_no, 2)
        self.assertEqual(len(self.snapshot()["shipment_revisions"]), len(before["shipment_revisions"]) + 1)
        for table in before.keys() - {"shipment_revisions"}:
            self.assertEqual(self.snapshot()[table], before[table], table)

    def test_price_change_rejects_invalid_ids_versions_and_non_sale_movements(self):
        sale = self.ship(150)
        for identifier, revision in ((0, 0), (True, 0), (999999, 0), (sale.id, -1), (sale.id, True)):
            before = self.snapshot()
            with self.subTest(identifier=identifier, revision=revision), self.assertRaises(ValidationError):
                self.store.confirm_sale_price(identifier, expected_revision_no=revision, sale_unit_price_yen=180)
            self.assertEqual(self.snapshot(), before)
        targets = [self.ship(kind=kind) for kind in ("OTHER", "VENDING_RESTOCK")]
        self.store.adjust_stock("A", 1, "INVENTORY_COUNT")
        targets += list(self.store.list_stock_history(kind="adjustment").items)
        targets += list(self.store.list_stock_history(kind="receipt").items)
        for target in targets:
            before = self.snapshot()
            with self.subTest(kind=target.kind, category=target.shipment_kind), self.assertRaises(ValidationError):
                self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=180)
            self.assertEqual(self.snapshot(), before)

    def test_duplicate_cancelled_non_sale_and_conflicting_confirmations_are_rejected(self):
        target = self.ship()
        before = self.snapshot()
        with self.assertRaises(ConflictError):
            self.store.confirm_sale_price(target.id, expected_revision_no=1, sale_unit_price_yen=10)
        self.assertEqual(self.snapshot(), before)
        self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=10)
        before = self.snapshot()
        with self.assertRaises(ConflictError):
            self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=20)
        self.assertEqual(self.snapshot(), before)
        unchanged = self.store.confirm_sale_price(target.id, expected_revision_no=1, sale_unit_price_yen=10)
        self.assertEqual(unchanged.shipment_revision_no, 1)
        self.assertEqual(self.snapshot(), before)
        changed = self.store.confirm_sale_price(target.id, expected_revision_no=1, sale_unit_price_yen=20)
        self.assertEqual((changed.sale_unit_price_yen, changed.shipment_revision_no), (20, 2))
        for target in (self.ship(), self.ship(kind="OTHER")):
            self.store.cancel_shipment(target.id)
            before = self.snapshot()
            with self.assertRaises(ValidationError):
                self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=20)
            self.assertEqual(self.snapshot(), before)

    def test_pending_filter_and_cursor_include_only_live_unknown_price_sales(self):
        pending = [self.ship().id for _ in range(3)]
        self.ship(0)
        self.ship(kind="OTHER")
        cancelled = self.ship()
        self.store.cancel_shipment(cancelled.id)
        first = self.store.list_stock_history(pending_sales_only=True, limit=2)
        second = self.store.list_stock_history(cursor=first.next_cursor, limit=2)
        self.assertEqual([item.id for item in first.items + second.items], pending[::-1])
        with self.assertRaises(ValidationError):
            self.store.list_stock_history(cursor=first.next_cursor, pending_sales_only=False)

    def test_original_sale_month_confirmation_and_cross_month_cancellation(self):
        target = self.ship(day="2026-10-31")
        self.ship(0, day="2026-10-31")
        self.ship(50, day="2026-11-01")
        self.assertEqual(self.store.sales_summary("2026-10")["pending_quantity"], 2)
        with patch("schema.current_timestamps", return_value=("2026-11-14", "2026-11-14T00:00:00Z")):
            self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=300)
        self.assertEqual(self.store.sales_summary("2026-10")["total_yen"], 600)
        self.assertEqual(self.store.sales_summary("2026-11")["total_yen"], 100)
        self.store.update_product("A", "ノート", 6, 2, sale_unit_price_yen=999)
        self.assertEqual(self.store.sales_summary("2026-10")["total_yen"], 600)
        self.store.cancel_shipment(target.id)
        self.assertEqual(self.store.sales_summary("2026-10")["total_yen"], 0)

    def test_summary_counts_more_than_one_page_and_uses_integer_arithmetic(self):
        for _ in range(55):
            self.ship(10, quantity=1)
        self.ship(None, quantity=3)
        self.ship(0)
        self.ship(kind="VENDING_RESTOCK")
        self.assertEqual(len(self.store.list_stock_history(kind="shipment").items), 50)
        self.assertEqual(self.store.sales_summary(), dict(month=schema.current_timestamps()[0][:7],
                                                        total_yen=550, pending_count=1, pending_quantity=3))
        self.ship(MAX_INTEGER, quantity=2)
        self.assertEqual(self.store.sales_summary()["total_yen"], 550 + MAX_INTEGER * 2)

    def test_multi_product_monthly_totals_with_migrated_shipments_and_later_confirmation(self):
        database = self.directory / "multi-product-v2.sqlite3"
        schema.create_v2_database(database)
        with closing(InventoryStore(database)) as store:
            for code in ("A", "B"):
                store.add_product(code, f"商品{code}", 6, 0)
                store.receive(code, bottles=1000)
                with patch("schema.current_timestamps", return_value=("2026-10-01", "2026-10-01T00:00:00Z")):
                    store.ship(code, 4)
            old_ids = [item.id for item in store.list_stock_history(kind="shipment").items]
        migration.migrate_v2_to_v3(database, self.directory / "multi-product-before-v2.sqlite3")

        # Expectations come from quantities/prices supplied here, never from DB aggregates.
        sales = [("A", "2026-10-05", 3, 125), ("B", "2026-10-06", 4, 275),
                 ("A", "2026-10-07", 2, 0), ("B", "2026-10-08", 3, 0),
                 ("A", "2026-11-01", 3, 111), ("B", "2026-11-02", 4, 222)]
        sales += [("A" if index % 2 == 0 else "B", "2026-10-20", 1 + index % 3, 10 + index % 2)
                  for index in range(55)]
        pending = [("A", "2026-10-09", 5), ("B", "2026-10-10", 7), ("B", "2026-11-03", 5)]
        later = [("A", "2026-10-11", 31, 100), ("B", "2026-10-12", 37, 200)]

        def expected(month, confirmed, unresolved):
            return dict(month=month,
                        total_yen=sum(quantity * price for _, day, quantity, price in confirmed if day[:7] == month),
                        pending_count=sum(day[:7] == month for _, day, _ in unresolved),
                        pending_quantity=sum(quantity for _, day, quantity in unresolved if day[:7] == month))

        with closing(InventoryStore(database)) as store:
            def ship(code, day, quantity, **fields):
                with patch("schema.current_timestamps", return_value=(day, day + "T01:00:00Z")):
                    store.ship(code, quantity, **fields)
                return store.list_stock_history(kind="shipment", limit=1).items[0].id

            confirmed_ids = [ship(code, day, quantity, shipment_kind="SALE", sale_unit_price_yen=price)
                             for code, day, quantity, price in sales]
            pending_ids = [ship(code, day, quantity, shipment_kind="SALE") for code, day, quantity in pending]
            later_ids = [ship(code, day, quantity, shipment_kind="SALE") for code, day, quantity, _ in later]
            for code in ("A", "B"):
                for kind in ("VENDING_RESTOCK", "OTHER"):
                    ship(code, "2026-10-15", 13, shipment_kind=kind)
                for price in (999, None):
                    identifier = ship(code, "2026-10-16", 23, shipment_kind="SALE", sale_unit_price_yen=price)
                    with patch("schema.current_timestamps", return_value=("2026-11-14", "2026-11-14T00:00:00Z")):
                        store.cancel_shipment(identifier)
            page = store.list_stock_history(kind="shipment")
            self.assertEqual(len(page.items), 50)
            self.assertNotIn(confirmed_ids[0], [item.id for item in page.items])
            self.assertTrue(all(store.get_stock_history(identifier).sale_unit_price_yen is None
                                for identifier in pending_ids + later_ids))
            for identifier, (_, _, _, price) in zip(confirmed_ids, sales):
                if price == 0:
                    self.assertEqual(store.get_stock_history(identifier).sale_unit_price_yen, 0)
            for identifier in old_ids:
                self.assertIsNone(store.get_stock_history(identifier).shipment_kind)

            unresolved = pending + [(code, day, quantity) for code, day, quantity, _ in later]
            with closing(store.open_history_reader()) as reader:
                for month in ("2026-10", "2026-11", "2026-12"):
                    self.assertEqual(store.sales_summary(month), expected(month, sales, unresolved))
                    self.assertEqual(reader.sales_summary(month), expected(month, sales, unresolved))
                for identifier, (_, _, _, price) in zip(later_ids, later):
                    with patch("schema.current_timestamps", return_value=("2026-11-14", "2026-11-14T00:00:00Z")):
                        store.confirm_sale_price(identifier, expected_revision_no=0, sale_unit_price_yen=price)
                for month in ("2026-10", "2026-11", "2026-12"):
                    self.assertEqual(store.sales_summary(month), expected(month, sales + later, pending))
                    self.assertEqual(reader.sales_summary(month), expected(month, sales + later, pending))

    def test_v3_adjustment_rechecks_latest_stock_and_rolls_back_failed_history_insert(self):
        displayed_stock = self.store.get_product("A").stock
        with closing(InventoryStore(self.database)) as other:
            other.ship("A", 2, shipment_kind="SALE", sale_unit_price_yen=150)
        before = self.snapshot()
        with self.assertRaises(ConflictError):
            self.store.adjust_stock("A", -3, "OTHER", expected_stock=displayed_stock)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.store._connection.in_transaction)
        self.store._connection.execute("""CREATE TEMP TRIGGER reject_adjustment
            BEFORE INSERT ON stock_movements WHEN NEW.kind = 'adjustment'
            BEGIN SELECT RAISE(ABORT, 'injected adjustment failure'); END""")
        statements = []
        self.store._connection.set_trace_callback(statements.append)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.adjust_stock("A", -3, "OTHER", expected_stock=displayed_stock - 2)
        finally:
            self.store._connection.set_trace_callback(None)
        self.assertEqual(statements[0], "BEGIN IMMEDIATE")
        self.assertTrue(any(sql.startswith("UPDATE") for sql in statements))
        self.assertEqual(statements[-1], "ROLLBACK")
        self.assertNotIn("COMMIT", statements)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.store._connection.in_transaction)

    def test_metadata_insert_and_commit_failures_roll_back_stock_movements_and_sales(self):
        before = self.snapshot()
        self.store._connection.execute("""CREATE TEMP TRIGGER reject_sales BEFORE INSERT ON shipment_revisions
            BEGIN SELECT RAISE(ABORT, 'injected sales failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.ship(100)
        self.assertEqual(self.snapshot(), before)
        self.store._connection.execute("DROP TRIGGER reject_sales")
        commits = []

        def deny_commit(action, argument, *_args):
            if action == sqlite3.SQLITE_TRANSACTION and argument == "COMMIT":
                commits.append(argument)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.store._connection.set_authorizer(deny_commit)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=100)
        finally:
            self.store._connection.set_authorizer(None)
        self.assertEqual(commits, ["COMMIT"])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.store._connection.in_transaction)

    def test_failed_confirmation_preserves_all_tables(self):
        target = self.ship()
        before = self.snapshot()
        self.store._connection.execute("""CREATE TEMP TRIGGER reject_confirm BEFORE INSERT ON shipment_revisions
            WHEN NEW.revision_no = 1 BEGIN SELECT RAISE(ABORT, 'injected confirmation failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=100)
        self.assertEqual(self.snapshot(), before)

    def test_ignored_movement_attachment_and_confirmation_inserts_do_not_commit_partial_data(self):
        for table in ("stock_movements", "shipment_revisions"):
            before = self.snapshot()
            self.store._connection.execute(f"""CREATE TEMP TRIGGER ignore_write BEFORE INSERT ON {table}
                BEGIN SELECT RAISE(IGNORE); END""")
            try:
                with self.assertRaises(sqlite3.IntegrityError):
                    self.ship(10)
            finally:
                self.store._connection.execute("DROP TRIGGER ignore_write")
            self.assertEqual(self.snapshot(), before)
        target = self.ship()
        before = self.snapshot()
        self.store._connection.execute("""CREATE TEMP TRIGGER ignore_confirmation BEFORE INSERT ON shipment_revisions
            BEGIN SELECT RAISE(IGNORE); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=10)
        self.assertEqual(self.snapshot(), before)

    def test_confirmation_commit_failure_rolls_back_every_table(self):
        target = self.ship()
        before = self.snapshot()
        commits = []

        def deny_commit(action, argument, *_args):
            if action == sqlite3.SQLITE_TRANSACTION and argument == "COMMIT":
                commits.append(argument)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.store._connection.set_authorizer(deny_commit)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=10)
        finally:
            self.store._connection.set_authorizer(None)
        self.assertEqual(commits, ["COMMIT"])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.store._connection.in_transaction)

    def test_two_connections_cannot_confirm_the_same_expected_version_twice(self):
        target = self.ship()
        before = self.snapshot()
        barrier = Barrier(2)

        def confirm(price):
            with closing(InventoryStore(self.database)) as writer:
                barrier.wait(timeout=10)
                try:
                    writer.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=price)
                    return "saved"
                except ConflictError:
                    return "conflict"

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(confirm, (10, 20)))
        self.assertCountEqual(results, ["saved", "conflict"])
        self.assertEqual(len(self.snapshot()["shipment_revisions"]), len(before["shipment_revisions"]) + 1)
        for table in before.keys() - {"shipment_revisions"}:
            self.assertEqual(self.snapshot()[table], before[table])

    def test_two_shipments_recheck_inventory_and_commit_one_attachment_each(self):
        self.store.ship("A", 999, shipment_kind="OTHER")
        before = self.snapshot()
        barrier = Barrier(2)

        def ship(_unused):
            with closing(InventoryStore(self.database)) as writer:
                barrier.wait(timeout=10)
                try:
                    writer.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=10)
                    return "saved"
                except ValidationError:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(ship, (1, 2)))
        self.assertCountEqual(results, ["saved", "rejected"])
        self.assertEqual(self.store.get_product("A").stock, 0)
        self.assertEqual(len(self.snapshot()["stock_movements"]), len(before["stock_movements"]) + 1)
        self.assertEqual(len(self.snapshot()["shipment_revisions"]), len(before["shipment_revisions"]) + 1)

    def test_append_only_database_guards_and_non_sale_confirmation(self):
        target = self.ship(kind="OTHER")
        for statement in ("UPDATE shipment_revisions SET sale_unit_price_yen=20",
                          "DELETE FROM shipment_revisions",
                          "INSERT OR REPLACE INTO shipment_revisions SELECT * FROM shipment_revisions"):
            before = self.snapshot()
            with self.assertRaises(sqlite3.IntegrityError):
                self.store._connection.execute(statement)
            self.assertEqual(self.snapshot(), before)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store._connection.execute("""INSERT INTO shipment_revisions VALUES (?,1,'SALE',20,NULL,'now')""",
                                           (target.id,))

    def test_five_column_csv_supplier_receipt_and_procurement_still_work_on_v3(self):
        csv = self.directory / "five-columns.csv"
        csv.write_text("商品コード,商品名,ケース入数,発注点,初期在庫数\nC,商品,6,1,2\n", encoding="utf-8")
        self.store.import_products(read_product_csv(csv))
        self.assertIsNone(self.store.get_product("C").sale_unit_price_yen)
        with closing(SupplierStore(self.database)) as suppliers, closing(ReceiptStore(self.database)) as receipts:
            supplier = suppliers.add_supplier("雑貨")
            receipts.receive("A", bottles=1, supplier_id=supplier.id, purchase_total_yen=100)
            target = self.store.list_stock_history(kind="receipt").items[0]
            result = receipts.revise_procurement(target.id, expected_revision_no=0,
                                                purchase_total_yen=200, reason="伝票訂正")
            self.assertEqual(result.purchase_total_yen, 200)
            self.assertEqual(receipts.get_product("A").sale_unit_price_yen, 150)

    def test_populated_v3_backup_restore_and_read_only_reader(self):
        target = self.ship()
        self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=70)
        self.ship(kind="OTHER", reason="展示")
        expected = backup.validate_database(self.database)
        restored = self.directory / "restored.sqlite3"
        restore_database(self.database, restored)
        self.assertEqual(backup.validate_database(restored), expected)
        with closing(HistoryReader(restored)) as reader:
            self.assertEqual(reader.sales_summary()["total_yen"], 140)
            self.assertEqual(reader.get_stock_history(target.id).sale_unit_price_yen, 70)
        self.assertEqual(backup.validate_database(self.database), expected)

    def test_automatic_backup_detects_price_confirmation_without_new_stock_or_product_history(self):
        target = self.ship()
        manager = backup.BackupManager(self.database, self.directory / "backups",
                                       state_root=self.directory / "state")
        first = manager.run(trigger="startup")
        self.assertTrue(first.success, first.message)
        before = backup.validate_database(first.path)
        self.store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=70)
        second = manager.run(trigger="shutdown")
        self.assertTrue(second.success, second.message)
        self.assertFalse(second.skipped)
        after = backup.validate_database(second.path)
        self.assertEqual(before["movement_max"], after["movement_max"])
        self.assertEqual(before["revision_max"], after["revision_max"])
        self.assertNotEqual(before["digest"], after["digest"])
        restored = self.directory / "manager-restored.sqlite3"
        restore_database(second.path, restored)
        with closing(InventoryStore(restored)) as store:
            self.assertEqual(store.get_product("A").sale_unit_price_yen, 150)
            self.assertEqual(store.get_stock_history(target.id).sale_unit_price_yen, 70)

    def test_legacy_shipments_remain_unclassified_after_migration(self):
        old = self.directory / "old-v2.sqlite3"
        schema.create_v2_database(old)
        with closing(InventoryStore(old)) as store:
            store.add_product("A", "商品", 1, 0)
            store.receive("A", bottles=10)
            store.ship("A", 1)
            with store._history_write():
                store._connection.execute("UPDATE products SET stock = stock - 1 WHERE code='A'")
                store._connection.execute("""INSERT INTO stock_movements
                    (product_code, product_revision_id, kind, quantity_delta, business_date, recorded_at, sale_unit_price_yen)
                    SELECT 'A', id, 'shipment', -1, ?, ?, 200 FROM product_revisions WHERE product_code='A'
                    ORDER BY id DESC LIMIT 1""", schema.current_timestamps())
        migration.migrate_v2_to_v3(old, self.directory / "old-copy.sqlite3")
        with closing(InventoryStore(old)) as store:
            self.assertEqual(store.sales_summary()["pending_count"], 0)
            self.assertEqual(store.sales_summary()["total_yen"], 0)
            self.assertIsNone(store.list_stock_history(kind="shipment").items[0].shipment_kind)
            self.assertEqual(store.list_stock_history(pending_sales_only=True).items, ())
            self.assertEqual(store._connection.execute(
                "SELECT count(*) FROM stock_movements WHERE sale_unit_price_yen=200").fetchone()[0], 1)
            for target in store.list_stock_history(kind="shipment").items:
                before = self.database.read_bytes(), old.read_bytes()
                with self.assertRaises(ValidationError):
                    store.confirm_sale_price(target.id, expected_revision_no=0, sale_unit_price_yen=180)
                self.assertEqual((self.database.read_bytes(), old.read_bytes()), before)

    def test_v1_v2_do_not_upgrade_and_reject_sales_fields_cleanly(self):
        for version in (1, 2):
            path = self.directory / f"legacy-{version}.sqlite3"
            if version == 2:
                schema.create_v2_database(path)
            with closing(InventoryStore(path)) as store:
                store.add_product("A", "商品", 1, 0)
                store.receive("A", bottles=3)
                store.ship("A", 1)
                self.assertEqual(schema.validate_schema(store._connection), version)
                with self.assertRaises(ValidationError):
                    store.ship("A", 1, shipment_kind="SALE")
                with self.assertRaises(ValidationError):
                    store.sales_summary()
                self.assertEqual(store.list_stock_history(pending_sales_only=True).items, ())


if __name__ == "__main__":
    unittest.main()
