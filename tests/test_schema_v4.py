"""v4 contracts on fresh SQLite files, including SQL bypass attempts."""

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import gc
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import backup
import schema
from inventory import HistoryReader, InitialProduct, InventoryStore, MAX_INTEGER
from receipts import ReceiptStore
from restore_backup import restore_database
from suppliers import SupplierStore


WORKSPACE = Path(__file__).resolve().parents[1]


class V4SchemaTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-v4-schema-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "new-v4.sqlite3"
        schema.create_v4_database(self.database)
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.connection = self.store._connection
        for code in ("A", "B"):
            self.store.add_product(code, "商品" + code, 6, 2, sale_unit_price_yen=100)

    def snapshot(self):
        return tuple(self.connection.iterdump())

    def movement(self, kind, delta, *, code="A", target=None, identifier=None, day="2026-11-01"):
        values = (identifier, code, kind, delta, day, day + "T00:00:00Z", target,
                  0 if kind == "receipt" else None, delta if kind == "receipt" else None,
                  6 if kind == "receipt" else None, code)
        with self.connection:
            return self.connection.execute("""
                INSERT INTO stock_movements
                    (id, product_code, kind, quantity_delta, business_date, recorded_at, reversal_of_id,
                     receive_cases, receive_bottles, case_size_at_receipt, product_revision_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        (SELECT MAX(id) FROM product_revisions WHERE product_code = ?))
            """, values).lastrowid

    def reverse(self, identifier):
        row = self.connection.execute("SELECT product_code, quantity_delta FROM stock_movements WHERE id=?",
                                      (identifier,)).fetchone()
        return self.movement("reversal", -row[1], code=row[0], target=identifier)

    def reject(self, operation):
        before = self.snapshot()
        with self.assertRaises(sqlite3.Error):
            with self.connection:
                operation()
        self.assertEqual(self.snapshot(), before)

    def eligible_product(self):
        opening = self.movement("opening", 6)
        with closing(SupplierStore(self.database)) as suppliers, closing(ReceiptStore(self.database)) as receipts:
            supplier = suppliers.add_supplier("共通仕入先")
            receipts.receive("A", bottles=5, supplier_id=supplier.id, purchase_total_yen=100)
            receipt = self.store.list_stock_history(kind="receipt").items[0].id
            receipts.revise_procurement(receipt, expected_revision_no=0,
                                        purchase_total_yen=110, reason="伝票訂正")
            receipts.receive("B", bottles=3, supplier_id=supplier.id)
        self.store.ship("A", 2, shipment_kind="SALE", sale_unit_price_yen=100)
        shipment = self.store.list_stock_history(kind="shipment").items[0].id
        self.store.confirm_sale_price(shipment, expected_revision_no=0, sale_unit_price_yen=120)
        adjustment = self.movement("adjustment", 2)
        self.reverse(adjustment)
        self.store.cancel_shipment(shipment)
        self.store.cancel_receipt(receipt)
        self.reverse(opening)
        self.assertEqual(self.store.get_product("A").stock, 0)
        return supplier.id

    def test_create_validate_reopen_and_no_automatic_upgrade(self):
        self.assertEqual(schema.validate_schema(self.connection), 4)
        schema.validate_lifecycle_history(self.connection)
        with closing(self.store.open_history_reader()) as reader:
            self.assertTrue(reader.sales_enabled)
        before = self.database.read_bytes()
        with closing(schema.open_database(self.database)) as connection:
            self.assertEqual(schema.validate_schema(connection), 4)
        self.assertEqual(self.database.read_bytes(), before)
        fresh = self.directory / "ordinary.sqlite3"
        with closing(InventoryStore(fresh)) as store:
            self.assertEqual(schema.validate_schema(store._connection), 1)

    def test_creation_rejects_existing_relative_and_sidecar_paths(self):
        before = self.database.read_bytes()
        with self.assertRaises(FileExistsError):
            schema.create_v4_database(self.database)
        with self.assertRaises(schema.SchemaError):
            schema.create_v4_database(Path("relative.sqlite3"))
        target = self.directory / "unused.sqlite3"
        Path(str(target) + "-wal").write_bytes(b"owned test sidecar")
        with self.assertRaises(schema.SchemaError):
            schema.create_v4_database(target)
        self.assertFalse(target.exists())
        self.assertEqual(self.database.read_bytes(), before)

    def test_state_transitions_are_audited_and_preserve_positive_stock(self):
        self.store.receive("A", bottles=5)
        ledger = tuple(self.connection.execute("SELECT * FROM stock_movements"))
        with self.connection:
            self.connection.execute("UPDATE products SET is_active=0 WHERE code='A'")
        self.assertFalse(self.store.get_product("A").is_active)
        self.assertEqual(self.store.get_product("A").stock, 5)
        with closing(HistoryReader(self.database)) as reader:
            history = reader.list_product_history("A").items[0]
            self.assertTrue(history.before.is_active)
            self.assertFalse(history.after.is_active)
        count = self.connection.execute("SELECT count(*) FROM product_revisions").fetchone()[0]
        with self.connection:
            self.connection.execute("UPDATE products SET is_active=0 WHERE code='A'")
        self.assertEqual(self.connection.execute("SELECT count(*) FROM product_revisions").fetchone()[0], count)
        with self.connection:
            self.connection.execute("UPDATE products SET is_active=1 WHERE code='A'")
        self.assertEqual(self.connection.execute("SELECT count(*) FROM product_revisions").fetchone()[0], count + 1)
        self.assertEqual(tuple(self.connection.execute("SELECT * FROM stock_movements")), ledger)
        for value in (2, -1, "bad", None):
            self.reject(lambda value=value: self.connection.execute(
                "UPDATE products SET is_active=? WHERE code='A'", (value,)))

    def test_inactive_rejects_all_new_stock_operations_but_allows_formal_cancellation(self):
        receipt = self.movement("receipt", 5)
        with self.connection:
            self.connection.execute("UPDATE products SET is_active=0 WHERE code='A'")
        for kind, delta in (("receipt", 1), ("shipment", -1), ("adjustment", 1), ("adjustment", -1)):
            self.reject(lambda kind=kind, delta=delta: self.movement(kind, delta))
        self.store.cancel_receipt(receipt)
        self.assertEqual(self.store.get_product("A").stock, 0)
        self.assertFalse(self.store.get_product("A").is_active)

    def test_zero_and_positive_opening_reversals_update_stock_exactly(self):
        for code, delta in (("A", 0), ("B", 7)):
            original = self.movement("opening", delta, code=code)
            undo = self.reverse(original)
            self.assertEqual(tuple(self.connection.execute(
                "SELECT quantity_delta, reversal_of_id FROM stock_movements WHERE id=?", (undo,)).fetchone()),
                             (-delta, original))
            self.assertEqual(self.store.get_product(code).stock, 0)
        schema.validate_lifecycle_history(self.connection)

    def test_adjustment_formal_reversal_and_normal_receipt_shipment_cancellations(self):
        self.store.receive("A", bottles=10)
        receipt = self.store.list_stock_history(kind="receipt").items[0].id
        self.store.ship("A", 2, shipment_kind="OTHER")
        shipment = self.store.list_stock_history(kind="shipment").items[0].id
        self.store.adjust_stock("A", 3, "OTHER")
        adjustment = self.store.list_stock_history(kind="adjustment").items[0].id
        self.reverse(adjustment)
        self.store.cancel_shipment(shipment)
        self.store.cancel_receipt(receipt)
        self.assertEqual(self.store.get_product("A").stock, 0)
        schema.validate_lifecycle_history(self.connection)

    def test_bad_reversal_links_quantities_order_and_duplicate_are_atomic(self):
        receipt = self.movement("receipt", 8, identifier=100)
        other = self.movement("receipt", 1, code="B")
        for target, delta, identifier in ((receipt, -7, None), (other, -1, None),
                                          (999999, -1, None), (receipt, -8, 0), (receipt, -8, -1),
                                          (receipt, -8, 50)):
            self.reject(lambda target=target, delta=delta, identifier=identifier:
                        self.movement("reversal", delta, target=target, identifier=identifier))
        undo = self.reverse(receipt)
        self.reject(lambda: self.reverse(receipt))
        self.reject(lambda: self.reverse(undo))
        self.reject(lambda: self.movement("reversal", 0, target=other))

    def test_explicit_movement_id_cannot_be_inserted_backwards(self):
        self.movement("opening", 0, identifier=100)
        self.reject(lambda: self.movement("adjustment", 1, identifier=50))

    def test_opening_checks_all_later_originals_and_uses_ids_not_dates(self):
        opening = self.movement("opening", 10, day="2026-11-20")
        receipt = self.movement("receipt", 1, day="2026-01-01")
        shipment = self.movement("shipment", -1, day="2026-01-01")
        plus = self.movement("adjustment", 2)
        minus = self.movement("adjustment", -2)
        for identifier in (receipt, shipment, plus, minus):
            self.reject(lambda: self.reverse(opening))
            self.reverse(identifier)
        self.reverse(opening)
        # New operations after a valid opening cancellation do not invalidate it.
        self.movement("receipt", 1)
        schema.validate_lifecycle_history(self.connection)

    def test_zero_opening_cannot_bypass_pending_later_movement(self):
        opening = self.movement("opening", 0)
        self.movement("receipt", 1)
        self.reject(lambda: self.reverse(opening))

    def test_opening_is_first_and_zero_non_opening_operations_are_rejected(self):
        self.movement("receipt", 1)
        self.reject(lambda: self.movement("opening", 0))
        for kind in ("receipt", "shipment", "adjustment", "reversal"):
            self.reject(lambda kind=kind: self.movement(kind, 0))

    def test_stock_cannot_be_forged_and_range_limits_are_enforced(self):
        self.reject(lambda: self.connection.execute("UPDATE products SET stock=1 WHERE code='A'"))
        self.reject(lambda: self.connection.execute(
            "INSERT INTO products(code,name,case_size,reorder_point,stock) VALUES ('C','商品',1,0,1)"))
        self.movement("opening", MAX_INTEGER)
        self.reject(lambda: self.movement("adjustment", 1))
        shipment = self.movement("shipment", -1)
        self.movement("adjustment", 1)
        self.reject(lambda: self.reverse(shipment))
        self.reject(lambda: self.movement("shipment", -MAX_INTEGER, code="B"))
        schema.validate_lifecycle_history(self.connection)

    def test_ordered_balance_handles_large_valid_ledgers(self):
        opening = self.movement("opening", MAX_INTEGER, day="2026-12-01")
        self.reverse(opening)
        for _ in range(3):
            identifier = self.movement("receipt", MAX_INTEGER, day="2026-01-01")
            self.reverse(identifier)
        self.assertEqual(self.store.get_product("A").stock, 0)
        schema.validate_lifecycle_history(self.connection)

    def test_delete_zero_stock_without_stock_history_and_reuse_code(self):
        old_id = self.connection.execute("SELECT MAX(id) FROM product_revisions").fetchone()[0]
        with self.connection:
            self.connection.execute("DELETE FROM products WHERE code='A'")
        self.assertFalse(self.connection.execute("SELECT 1 FROM product_revisions WHERE product_code='A'").fetchone())
        self.store.add_product("A", "再登録", 1, 0)
        self.assertGreater(self.connection.execute("SELECT MAX(id) FROM product_revisions").fetchone()[0], old_id)

    def test_delete_all_cancelled_history_preserves_other_product_suppliers_and_sequences(self):
        supplier = self.eligible_product()
        other = [tuple(row) for row in self.connection.execute("SELECT * FROM stock_movements WHERE product_code='B'")]
        suppliers = [tuple(row) for row in self.connection.execute("SELECT * FROM suppliers")]
        sequences = [tuple(row) for row in self.connection.execute("SELECT * FROM sqlite_sequence ORDER BY name")]
        with self.connection:
            self.connection.execute("DELETE FROM products WHERE code='A'")
        for table in ("products", "product_revisions", "stock_movements"):
            key = "code" if table == "products" else "product_code"
            self.assertFalse(self.connection.execute(f"SELECT 1 FROM {table} WHERE {key}='A'").fetchone())
        self.assertFalse(self.connection.execute("SELECT 1 FROM shipment_revisions").fetchone())
        self.assertEqual(self.connection.execute("SELECT count(*) FROM receipt_procurement_revisions").fetchone()[0], 1)
        self.assertEqual([tuple(row) for row in self.connection.execute("SELECT * FROM stock_movements WHERE product_code='B'")], other)
        self.assertEqual([tuple(row) for row in self.connection.execute("SELECT * FROM suppliers")], suppliers)
        self.assertEqual([tuple(row) for row in self.connection.execute("SELECT * FROM sqlite_sequence ORDER BY name")], sequences)
        self.assertEqual(self.connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        schema.validate_lifecycle_history(self.connection)
        self.assertIsNotNone(self.connection.execute("SELECT 1 FROM suppliers WHERE id=?", (supplier,)).fetchone())

    def test_delete_rejects_positive_stock_and_balanced_but_uncancelled_movements(self):
        self.movement("opening", 1)
        self.reject(lambda: self.connection.execute("DELETE FROM products WHERE code='A'"))
        self.movement("shipment", -1)
        self.assertEqual(self.store.get_product("A").stock, 0)
        self.reject(lambda: self.connection.execute("DELETE FROM products WHERE code='A'"))

    def test_zero_opening_must_be_formally_cancelled_before_delete(self):
        opening = self.movement("opening", 0)
        self.reject(lambda: self.connection.execute("DELETE FROM products WHERE code='A'"))
        self.reverse(opening)
        with self.connection:
            self.connection.execute("DELETE FROM products WHERE code='A'")

    def test_individual_history_delete_update_replace_and_parent_bypasses_are_rejected(self):
        supplier = self.eligible_product()
        for table in ("product_revisions", "stock_movements", "shipment_revisions", "receipt_procurement_revisions"):
            for sql in (f"DELETE FROM {table}", f"UPDATE {table} SET rowid=rowid" if table in (
                    "product_revisions", "stock_movements") else f"UPDATE {table} SET revision_no=revision_no",
                        f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}"):
                self.reject(lambda sql=sql: self.connection.execute(sql))
        self.reject(lambda: self.connection.execute("UPDATE products SET code='C' WHERE code='A'"))
        self.reject(lambda: self.connection.execute("INSERT OR REPLACE INTO products SELECT * FROM products WHERE code='A'"))
        self.reject(lambda: self.connection.execute("DELETE FROM suppliers WHERE id=?", (supplier,)))

    def test_delete_failure_at_each_dependency_rolls_back_the_entire_statement(self):
        self.eligible_product()
        for table in ("shipment_revisions", "receipt_procurement_revisions", "stock_movements", "product_revisions"):
            with self.connection:
                self.connection.execute(f"CREATE TRIGGER injected_failure BEFORE DELETE ON {table} "
                                        "BEGIN SELECT RAISE(ABORT, 'injected deletion failure'); END")
            self.reject(lambda: self.connection.execute("DELETE FROM products WHERE code='A'"))
            with self.connection:
                self.connection.execute("DROP TRIGGER injected_failure")

    def test_bulk_delete_failure_restores_an_earlier_eligible_product(self):
        self.movement("receipt", 1, code="B")
        self.reject(lambda: self.connection.execute("DELETE FROM products"))

    def test_existing_sales_procurement_csv_and_backup_restore_on_v4(self):
        self.store.import_products((InitialProduct(2, "CSV", "取込", 6, 1, 4),))
        self.assertEqual(self.store.get_product("CSV").stock, 4)
        self.assertTrue(self.store.get_product("CSV").is_active)
        with closing(SupplierStore(self.database)) as suppliers, closing(ReceiptStore(self.database)) as receipts:
            supplier = suppliers.add_supplier("雑貨")
            receipts.receive("A", bottles=5, supplier_id=supplier.id, purchase_total_yen=10)
            receipt = self.store.list_stock_history(kind="receipt").items[0].id
            receipts.revise_procurement(receipt, expected_revision_no=0, purchase_total_yen=11, reason="訂正")
        self.store.ship("A", 2, shipment_kind="SALE", sale_unit_price_yen=100)
        shipment = self.store.list_stock_history(kind="shipment").items[0].id
        self.store.confirm_sale_price(shipment, expected_revision_no=0, sale_unit_price_yen=150)
        self.assertEqual(self.store.list_stock_history(kind="shipment", shipment_kind="SALE").items[0].id, shipment)
        self.assertEqual(self.store.sales_summary()["total_yen"], 300)
        self.store.update_product("A", "改名", 12, 1, sale_unit_price_yen=200)
        self.store.cancel_shipment(shipment)
        self.assertEqual(self.store.sales_summary()["total_yen"], 0)
        before = backup.validate_database(self.database)
        restored = self.directory / "restored.sqlite3"
        restore_database(self.database, restored)
        self.assertEqual(backup.validate_database(restored), before)

    def test_v4_gui_exposes_lifecycle_sales_and_procurement(self):
        from app import InventoryApp
        self.addCleanup(gc.collect)
        # 第1段階の起動拒否は、業務機能の実装後は実GUIの接続検証に置き換える。
        app = InventoryApp(self.store, db_kind="test")
        self.addCleanup(app.destroy)
        app.withdraw()
        self.assertTrue(app._lifecycle_enabled)
        self.assertTrue(app._sales_enabled)
        self.assertTrue(app._procurement_enabled)
        self.assertTrue(app.include_inactive_check.winfo_exists())
        app.refresh_products(preferred_code="A")
        self.assertFalse(app.product_state_button.instate(["disabled"]))
        self.assertEqual(app.product_state_button.cget("text"), "無効化")

    def test_tampered_v4_protection_is_rejected(self):
        with self.connection:
            self.connection.execute("DROP TRIGGER products_guard_delete")
        with self.assertRaises(schema.SchemaError):
            schema.validate_schema(self.connection)

    def test_state_audit_failure_rolls_back_product_state(self):
        self.store.receive("A", bottles=2)
        with self.connection:
            self.connection.execute("""CREATE TRIGGER reject_state_audit BEFORE INSERT ON product_revisions
                BEGIN SELECT RAISE(ABORT, 'injected audit failure'); END""")
        self.reject(lambda: self.connection.execute("UPDATE products SET is_active=0 WHERE code='A'"))
        self.assertTrue(self.store.get_product("A").is_active)
        self.assertEqual(self.store.get_product("A").stock, 2)

    def test_raw_foreign_key_connection_cannot_bypass_protection_with_replace(self):
        self.eligible_product()
        before = self.snapshot()
        with closing(sqlite3.connect(self.database)) as raw:
            raw.execute("PRAGMA foreign_keys=ON")
            raw.execute("PRAGMA recursive_triggers=OFF")
            self.assertEqual(raw.execute("PRAGMA foreign_keys").fetchone(), (1,))
            for table in ("products", "product_revisions", "stock_movements",
                          "shipment_revisions", "receipt_procurement_revisions"):
                with self.subTest(table=table):
                    with self.assertRaises(sqlite3.Error):
                        with raw:
                            raw.execute(f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}")
                    self.assertEqual(self.snapshot(), before)

    def test_competing_cancellations_commit_exactly_once(self):
        receipt = self.movement("receipt", 2)
        barrier = Barrier(2)

        def cancel():
            with closing(schema._connect(self.database, "rw")) as connection:
                barrier.wait(timeout=10)
                try:
                    with connection:
                        connection.execute("BEGIN IMMEDIATE")
                        connection.execute("""INSERT INTO stock_movements
                            (product_code,product_revision_id,kind,quantity_delta,business_date,recorded_at,reversal_of_id)
                            SELECT product_code,product_revision_id,'reversal',-quantity_delta,
                                   business_date,recorded_at,id FROM stock_movements WHERE id=?""", (receipt,))
                    return "saved"
                except sqlite3.Error:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: cancel(), range(2)))
        self.assertCountEqual(outcomes, ["saved", "rejected"])
        self.assertEqual(self.store.get_product("A").stock, 0)
        self.assertEqual(self.connection.execute("SELECT count(*) FROM stock_movements WHERE reversal_of_id=?",
                                                 (receipt,)).fetchone()[0], 1)
        schema.validate_lifecycle_history(self.connection)

    def test_delete_rechecks_a_change_from_another_connection(self):
        self.assertEqual(self.store.get_product("A").stock, 0)
        with closing(InventoryStore(self.database)) as other:
            other.receive("A", bottles=1)
        self.reject(lambda: self.connection.execute("DELETE FROM products WHERE code='A'"))

    def test_multirow_movement_failure_rolls_back_earlier_rows_and_stock(self):
        self.reject(lambda: self.connection.execute("""INSERT INTO stock_movements
            (product_code,product_revision_id,kind,quantity_delta,business_date,recorded_at)
            VALUES ('A',(SELECT MAX(id) FROM product_revisions WHERE product_code='A'),'adjustment',1,'d','t'),
                   ('A',(SELECT MAX(id) FROM product_revisions WHERE product_code='A'),'shipment',-2,'d','t')"""))

    def test_product_with_no_revision_or_movement_can_be_deleted(self):
        with self.connection:
            self.connection.execute("INSERT INTO products(code,name,case_size,reorder_point) VALUES ('RAW','商品',1,0)")
            self.connection.execute("DELETE FROM products WHERE code='RAW'")
        self.assertFalse(self.connection.execute("SELECT 1 FROM products WHERE code='RAW'").fetchone())
