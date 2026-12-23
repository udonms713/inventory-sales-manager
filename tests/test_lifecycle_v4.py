"""v4 business APIs on fresh disposable SQLite files; no operational DB access."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest

import backup
import schema
from inventory import CancellationError, ConflictError, InitialProduct, InventoryStore, MAX_INTEGER, ValidationError
from receipts import ReceiptStore
from restore_backup import restore_database
from suppliers import SupplierStore


WORKSPACE = Path(__file__).resolve().parents[1]
TABLES = ("products", "product_revisions", "stock_movements", "suppliers",
          "receipt_procurement_revisions", "shipment_revisions", "sqlite_sequence")


class LifecycleV4Tests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-lifecycle-api-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "fresh-v4.sqlite3"
        schema.create_v4_database(self.path)
        self.store = InventoryStore(self.path)
        self.addCleanup(self.store.close)
        self.connection = self.store._connection
        self.store.add_product("A", "商品A", 6, 2)
        self.store.add_product("B", "商品B", 6, 2)

    def snapshot(self):
        return {name: tuple(tuple(row) for row in self.connection.execute(f'SELECT * FROM "{name}" ORDER BY 1,2'))
                for name in TABLES}

    def latest(self, kind, code="A"):
        return self.store.list_stock_history(product_code=code, kind=kind).items[0].id

    def consistent(self):
        schema.validate_lifecycle_history(self.connection)
        self.assertEqual(self.connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def reject(self, action, exception=ValidationError, text=None):
        before = self.snapshot()
        with self.assertRaises(exception) as caught:
            action()
        if text:
            self.assertIn(text, str(caught.exception))
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.connection.in_transaction)
        return caught.exception

    def opening(self, quantity=5, code="O"):
        self.store.import_products((InitialProduct(2, code, "初期商品", 6, 0, quantity),))
        return self.latest("opening", code)

    def eligible(self):
        opening = self.opening(5, "O")
        with closing(SupplierStore(self.path)) as suppliers, closing(ReceiptStore(self.path)) as receipts:
            supplier = suppliers.add_supplier("共有仕入先")
            receipts.receive("O", bottles=4, supplier_id=supplier.id, purchase_total_yen=100)
            receipt = self.latest("receipt", "O")
            receipts.revise_procurement(receipt, expected_revision_no=0, purchase_total_yen=120, reason="訂正")
            receipts.receive("B", bottles=3, supplier_id=supplier.id)
        self.store.ship("O", 2, shipment_kind="SALE", sale_unit_price_yen=100)
        shipment = self.latest("shipment", "O")
        self.store.confirm_sale_price(shipment, expected_revision_no=0, sale_unit_price_yen=120)
        self.store.adjust_stock("O", 1, "OTHER")
        self.store.cancel_adjustment(self.latest("adjustment", "O"))
        self.store.cancel_shipment(shipment)
        self.store.cancel_receipt(receipt)
        self.store.cancel_opening(opening)
        self.store.deactivate_product("O")
        self.consistent()
        return supplier.id

    def test_zero_and_positive_stock_states_are_idempotent_audited_without_stock_changes(self):
        self.store.receive("B", bottles=7)
        ledger = self.snapshot()["stock_movements"]
        for code, stock in (("A", 0), ("B", 7)):
            before = len(self.store.list_product_history(code).items)
            self.assertFalse(self.store.deactivate_product(code).is_active)
            self.store.deactivate_product(code)
            self.assertEqual(len(self.store.list_product_history(code).items), before + 1)
            self.assertEqual(self.store.get_product(code).stock, stock)
            self.assertTrue(self.store.reactivate_product(code).is_active)
            self.store.reactivate_product(code)
            self.assertEqual(len(self.store.list_product_history(code).items), before + 2)
            states = self.store.list_product_history(code).items
            self.assertFalse(states[0].before.is_active)
            self.assertTrue(states[0].after.is_active)
        self.assertEqual(self.snapshot()["stock_movements"], ledger)
        self.consistent()

    def test_default_list_search_and_opt_in_include_inactive(self):
        self.store.deactivate_product("A")
        self.assertEqual([p.code for p in self.store.list_products()], ["B"])
        self.assertEqual(self.store.list_products("商品A"), [])
        self.assertEqual([p.code for p in self.store.list_products("商品A", include_inactive=True)], ["A"])
        self.assertEqual([p.code for p in self.store.list_products(include_inactive=True)], ["A", "B"])
        self.reject(lambda: self.store.list_products(include_inactive="yes"))
        self.reject(lambda: self.store.add_product("A", "重複", 1, 0), text="重複")

    def test_inactive_rejects_both_receipt_apis_shipment_and_both_adjustment_directions(self):
        self.store.receive("A", bottles=5)
        self.store.deactivate_product("A")
        with closing(ReceiptStore(self.path)) as receipts:
            for action in (lambda: self.store.receive("A", bottles=1), lambda: receipts.receive("A", bottles=1),
                           lambda: self.store.ship("A", 1, shipment_kind="OTHER"),
                           lambda: self.store.adjust_stock("A", 1, "OTHER"),
                           lambda: self.store.adjust_stock("A", -1, "OTHER")):
                self.reject(action, text="無効")
        self.store.reactivate_product("A")
        self.store.receive("A", bottles=2)
        self.store.ship("A", 1, shipment_kind="OTHER")
        self.store.adjust_stock("A", -1, "DAMAGE")
        self.assertEqual(self.store.get_product("A").stock, 5)
        self.consistent()

    def test_all_cancellation_kinds_remain_available_while_inactive(self):
        opening = self.opening(5)
        self.store.receive("O", bottles=3)
        receipt = self.latest("receipt", "O")
        self.store.ship("O", 2, shipment_kind="OTHER")
        shipment = self.latest("shipment", "O")
        self.store.adjust_stock("O", 1, "OTHER")
        adjustment = self.latest("adjustment", "O")
        self.store.deactivate_product("O")
        with closing(self.store.open_history_reader()) as reader:
            self.assertEqual(len(reader.list_stock_history(product_code="O").items), 4)
        for identifier, cancel, stock in ((adjustment, self.store.cancel_adjustment, 6),
                                          (shipment, self.store.cancel_shipment, 8),
                                          (receipt, self.store.cancel_receipt, 5),
                                          (opening, self.store.cancel_opening, 0)):
            result = cancel(identifier)
            self.assertEqual(result.stock, stock)
            self.assertFalse(result.is_active)
            self.consistent()

    def test_positive_and_negative_adjustment_cancellations_keep_original_and_exact_link(self):
        self.store.receive("A", bottles=10)
        for delta in (3, -4):
            self.store.adjust_stock("A", delta, "OTHER")
            identifier = self.latest("adjustment")
            original = tuple(self.connection.execute("SELECT * FROM stock_movements WHERE id=?", (identifier,)).fetchone())
            self.assertEqual(self.store.cancel_adjustment(identifier).stock, 10)
            undo = self.store.list_stock_history(kind="reversal").items[0]
            self.assertEqual((undo.quantity_delta, undo.reversal_of_id), (-delta, identifier))
            self.assertEqual(tuple(self.connection.execute("SELECT * FROM stock_movements WHERE id=?", (identifier,)).fetchone()), original)
            self.assertEqual(self.reject(lambda: self.store.cancel_adjustment(identifier)).reason_code, "ALREADY_CANCELLED")
            self.assertEqual(self.reject(lambda: self.store.cancel_adjustment(undo.id)).reason_code, "REVERSAL")
        self.consistent()

    def test_adjustment_cancel_rejects_negative_stock_and_wrong_kind(self):
        self.store.adjust_stock("A", 2, "OTHER")
        adjustment = self.latest("adjustment")
        self.store.ship("A", 2, shipment_kind="OTHER")
        self.assertEqual(self.reject(lambda: self.store.cancel_adjustment(adjustment)).reason_code, "NEGATIVE_STOCK")
        shipment = self.latest("shipment")
        self.assertEqual(self.reject(lambda: self.store.cancel_adjustment(shipment)).reason_code, "UNSUPPORTED_KIND")

    def test_negative_adjustment_cancel_rejects_upper_limit(self):
        self.store.adjust_stock("A", MAX_INTEGER, "OTHER")
        self.store.adjust_stock("A", -1, "OTHER")
        identifier = self.latest("adjustment")
        self.store.receive("A", bottles=1)
        self.assertEqual(self.reject(lambda: self.store.cancel_adjustment(identifier)).reason_code, "INTEGER_OVERFLOW")

    def test_opening_without_later_history_and_zero_opening_cancel(self):
        for quantity, code in ((7, "O"), (0, "Z")):
            identifier = self.opening(quantity, code)
            self.assertTrue(self.store.check_cancellation(identifier, expected_kind="opening").can_cancel)
            self.assertEqual(self.store.cancel_opening(identifier).stock, 0)
            undo = self.store.list_stock_history(product_code=code, kind="reversal").items[0]
            self.assertEqual((undo.quantity_delta, undo.reversal_of_id), (-quantity, identifier))
            self.reject(lambda: self.store.cancel_opening(identifier), CancellationError)
        self.consistent()

    def test_opening_requires_formal_cancellation_of_each_later_original(self):
        opening = self.opening(7)
        self.store.receive("O", bottles=2)
        receipt = self.latest("receipt", "O")
        self.store.ship("O", 2, shipment_kind="OTHER")
        shipment = self.latest("shipment", "O")
        self.store.adjust_stock("O", 3, "OTHER")
        plus = self.latest("adjustment", "O")
        self.store.adjust_stock("O", -3, "OTHER")
        minus = self.latest("adjustment", "O")
        for identifier, cancel in ((receipt, self.store.cancel_receipt), (shipment, self.store.cancel_shipment),
                                   (plus, self.store.cancel_adjustment), (minus, self.store.cancel_adjustment)):
            self.assertEqual(self.reject(lambda: self.store.cancel_opening(opening)).reason_code, "PENDING_MOVEMENTS")
            cancel(identifier)
        self.assertEqual(self.store.cancel_opening(opening).stock, 0)
        self.consistent()

    def test_opening_cancellation_uses_ids_and_rechecks_after_preflight(self):
        from unittest.mock import patch
        with patch("schema.current_timestamps", return_value=("2026-12-20", "2026-12-20T00:00:00Z")):
            opening = self.opening(0)
        self.assertTrue(self.store.check_cancellation(opening).can_cancel)
        with closing(InventoryStore(self.path)) as other, patch(
                "schema.current_timestamps", return_value=("2026-01-01", "2026-01-01T00:00:00Z")):
            other.receive("O", bottles=1)
        self.assertEqual(self.reject(lambda: self.store.cancel_opening(opening)).reason_code, "PENDING_MOVEMENTS")

    def test_delete_no_movements_and_reuse_code(self):
        self.assertTrue(self.store.check_deletion("A").can_delete)
        self.store.delete_product("A")
        self.assertEqual(self.store.list_product_history("A").items, ())
        self.store.add_product("A", "再登録", 1, 0)
        self.assertTrue(self.store.get_product("A").is_active)
        self.consistent()

    def test_delete_removes_all_versions_and_preserves_every_other_row_and_sequence(self):
        supplier = self.eligible()
        before = self.snapshot()
        target_movements = {row[0] for row in before["stock_movements"] if row[1] == "O"}
        self.store.delete_product("O")
        after = self.snapshot()
        for name in TABLES:
            if name == "products":
                expected = tuple(row for row in before[name] if row[0] != "O")
            elif name in ("product_revisions", "stock_movements"):
                expected = tuple(row for row in before[name] if row[1] != "O")
            elif name in ("receipt_procurement_revisions", "shipment_revisions"):
                expected = tuple(row for row in before[name] if row[0] not in target_movements)
            else:
                expected = before[name]
            self.assertEqual(after[name], expected, name)
        self.assertEqual(self.store.get_product("B").stock, 3)
        self.assertIsNotNone(self.connection.execute("SELECT 1 FROM suppliers WHERE id=?", (supplier,)).fetchone())
        self.store.add_product("O", "再登録", 1, 0)
        self.consistent()

    def test_delete_rejects_stock_and_balanced_uncancelled_history_and_zero_opening(self):
        self.store.receive("A", bottles=2)
        self.reject(lambda: self.store.delete_product("A"), text="在庫が残")
        self.store.ship("A", 2, shipment_kind="OTHER")
        self.reject(lambda: self.store.delete_product("A"), text="未取消")
        self.opening(0)
        self.reject(lambda: self.store.delete_product("O"), text="未取消")

    def test_delete_failure_at_each_dependency_rolls_back_all_rows_and_sequences(self):
        self.eligible()
        for table in ("shipment_revisions", "receipt_procurement_revisions", "stock_movements", "product_revisions"):
            self.connection.execute(f"CREATE TEMP TRIGGER fail_delete BEFORE DELETE ON {table} "
                                    "BEGIN SELECT RAISE(ABORT,'injected lifecycle deletion failure'); END")
            try:
                self.reject(lambda: self.store.delete_product("O"), sqlite3.IntegrityError, "injected lifecycle deletion failure")
            finally:
                self.connection.execute("DROP TRIGGER fail_delete")
        self.consistent()

    def test_delete_and_state_change_recheck_confirmation_snapshots(self):
        old = self.store.get_product("A")
        revision = self.store.list_product_history("A").items[0].id
        with closing(InventoryStore(self.path)) as other:
            other.deactivate_product("A")
        self.reject(lambda: self.store.delete_product("A", expected_product=old), ConflictError)
        self.reject(lambda: self.store.deactivate_product("A", expected_product=old), ConflictError)
        self.store.reactivate_product("A")
        self.reject(lambda: self.store.delete_product("A", expected_product=old, expected_revision_id=revision), ConflictError)
        self.store.delete_product("A")
        self.store.add_product("A", "商品A", 6, 2)
        self.reject(lambda: self.store.delete_product("A", expected_product=old, expected_revision_id=revision), ConflictError)

    def test_delete_rechecks_new_movements_after_preflight(self):
        self.assertTrue(self.store.check_deletion("A").can_delete)
        with closing(InventoryStore(self.path)) as other:
            other.receive("A", bottles=1)
        self.reject(lambda: self.store.delete_product("A"), text="在庫が残")

    def test_state_history_and_cancellation_insert_failures_roll_back(self):
        self.connection.execute("CREATE TEMP TRIGGER fail_state BEFORE INSERT ON product_revisions "
                                "BEGIN SELECT RAISE(ABORT,'injected state failure'); END")
        try:
            self.reject(lambda: self.store.deactivate_product("A"), sqlite3.IntegrityError, "injected state failure")
        finally:
            self.connection.execute("DROP TRIGGER fail_state")
        self.store.adjust_stock("A", 2, "OTHER")
        identifier = self.latest("adjustment")
        self.connection.execute("CREATE TEMP TRIGGER fail_undo BEFORE INSERT ON stock_movements "
                                "BEGIN SELECT RAISE(ABORT,'injected undo failure'); END")
        try:
            self.reject(lambda: self.store.cancel_adjustment(identifier), sqlite3.IntegrityError, "injected undo failure")
        finally:
            self.connection.execute("DROP TRIGGER fail_undo")
        self.consistent()

    def test_competing_expected_stock_adjustments_commit_once_on_v4(self):
        barrier = Barrier(2)
        def adjust():
            with closing(InventoryStore(self.path)) as other:
                barrier.wait(timeout=10)
                try:
                    other.adjust_stock("A", 1, "OTHER", expected_stock=0)
                    return "saved"
                except ConflictError:
                    return "conflict"
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(lambda _: adjust(), range(2))), ["saved", "conflict"])
        self.assertEqual(self.store.get_product("A").stock, 1)
        self.assertEqual(len(self.store.list_stock_history(product_code="A").items), 1)
        self.consistent()

    def test_competing_delete_and_receipt_never_leave_partial_history(self):
        barrier = Barrier(2)
        def operate(action):
            with closing(InventoryStore(self.path)) as other:
                barrier.wait(timeout=10)
                try:
                    if action == "delete":
                        other.delete_product("A")
                    else:
                        other.receive("A", bottles=1)
                    return action, "saved"
                except ValidationError:
                    return action, "rejected"
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = dict(pool.map(operate, ("delete", "receipt")))
        self.assertCountEqual(results.values(), ["saved", "rejected"])
        if results["delete"] == "saved":
            self.assertEqual(self.store.list_product_history("A").items, ())
            self.assertEqual(self.store.list_stock_history(product_code="A").items, ())
            with self.assertRaises(ValidationError):
                self.store.get_product("A")
        else:
            self.assertEqual(self.store.get_product("A").stock, 1)
            self.assertEqual(len(self.store.list_stock_history(product_code="A").items), 1)
        self.consistent()

    def test_v4_commit_lock_failure_rolls_back_stock_cancellation_and_sequences(self):
        from unittest.mock import patch
        self.store.receive("A", bottles=2)
        receipt = self.latest("receipt")
        before = self.snapshot()
        with patch("schema.BUSY_TIMEOUT_MS", 40), closing(InventoryStore(self.path)) as contender:
            self.connection.execute("BEGIN")
            self.connection.execute("SELECT * FROM products").fetchall()
            try:
                with self.assertRaises(schema.DatabaseBusyError):
                    contender.cancel_receipt(receipt)
                self.assertFalse(contender._connection.in_transaction)
            finally:
                self.connection.rollback()
        self.assertEqual(self.snapshot(), before)
        self.consistent()

    def test_csv_backup_restore_preserves_inactive_state_and_formal_cancellations(self):
        self.eligible()
        restored = self.directory / "restored-v4.sqlite3"
        expected = backup.validate_database(self.path)
        restore_database(self.path, restored)
        self.assertEqual(backup.validate_database(restored), expected)
        with closing(InventoryStore(restored)) as store:
            self.assertFalse(store.get_product("O").is_active)
            store.delete_product("O")

    def test_old_versions_keep_operations_and_reject_new_lifecycle_apis(self):
        for version in (1, 2, 3):
            path = self.directory / f"fresh-v{version}.sqlite3"
            if version > 1:
                getattr(schema, f"create_v{version}_database")(path)
            with closing(InventoryStore(path)) as store:
                store.add_product("A", "旧商品", 6, 0)
                store.receive("A", bottles=2)
                receipt = store.list_stock_history().items[0].id
                store.cancel_receipt(receipt)
                for operation in (lambda: store.deactivate_product("A"), lambda: store.reactivate_product("A"),
                                  lambda: store.delete_product("A"), lambda: store.cancel_adjustment(receipt),
                                  lambda: store.cancel_opening(receipt)):
                    with self.assertRaisesRegex(ValidationError, "v4"):
                        operation()
                self.assertEqual(store.get_product("A").stock, 0)
                self.assertEqual(schema.validate_schema(store._connection), version)
