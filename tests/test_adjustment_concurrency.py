"""Expected-stock adjustment guarantees against explicit disposable databases."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from inventory import ConflictError, InventoryStore, MAX_INTEGER, ValidationError
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class AdjustmentConcurrencyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-adjustment-cas-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "adjustments.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("A", "調整用商品", 6, 0)
        self.store.receive("A", 0, 20)

    def snapshot(self):
        return (self.store.list_products(), self.store.list_stock_history().items,
                self.store.list_product_history().items)

    def assert_consistent(self):
        movements = self.store.list_stock_history(product_code="A").items
        self.assertEqual(self.store.get_product("A").stock,
                         sum(item.quantity_delta for item in movements))

    def test_legacy_three_argument_calls_keep_existing_range_and_signed_inputs(self):
        self.assertEqual(self.store.adjust_stock("A", "+10001", "OTHER").stock, 10021)
        self.assertEqual(self.store.adjust_stock("A", "-10001", "DAMAGE").stock, 20)
        self.assert_consistent()

    def test_explicit_none_preserves_unconditional_legacy_adjustment(self):
        with closing(InventoryStore(self.database)) as other:
            other.ship("A", 2)
        result = self.store.adjust_stock("A", -3, "INVENTORY_COUNT", expected_stock=None)
        self.assertEqual(result.stock, 15)
        self.assert_consistent()

    def test_matching_expected_stock_accepts_positive_and_negative_adjustment(self):
        for delta, expected, resulting in ((3, 20, 23), (-5, 23, 18)):
            with self.subTest(delta=delta):
                result = self.store.adjust_stock("A", delta, "OTHER", expected_stock=expected)
                self.assertEqual(result.stock, resulting)
                self.assertFalse(self.store._connection.in_transaction)
                self.assert_consistent()

    def test_stale_expected_stock_rejects_without_changing_stock_or_any_history(self):
        with closing(InventoryStore(self.database)) as other:
            other.ship("A", 2)
        before = self.snapshot()
        with self.assertRaisesRegex(ConflictError, "在庫が変更されました。最新の在庫を確認してください"):
            self.store.adjust_stock("A", -3, "INVENTORY_COUNT", expected_stock=20)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.store._connection.in_transaction)
        self.assert_consistent()

    def test_invalid_expected_stock_values_are_rejected_without_changes(self):
        before = self.snapshot()
        for expected in (True, False, "20", 20.0, -1, MAX_INTEGER + 1, object()):
            with self.subTest(expected=expected):
                with self.assertRaises(ValidationError):
                    self.store.adjust_stock("A", -3, "OTHER", expected_stock=expected)
                self.assertEqual(self.snapshot(), before)
                self.assertFalse(self.store._connection.in_transaction)

    def test_zero_and_integer_upper_boundary_are_valid_expectations(self):
        self.store.adjust_stock("A", -20, "OTHER", expected_stock=20)
        self.assertEqual(self.store.adjust_stock(
            "A", MAX_INTEGER, "OTHER", expected_stock=0).stock, MAX_INTEGER)
        self.assertEqual(self.store.adjust_stock(
            "A", -MAX_INTEGER, "OTHER", expected_stock=MAX_INTEGER).stock, 0)
        self.assert_consistent()

    def test_stock_comparison_is_after_begin_immediate_and_before_update(self):
        for version in (1, 2, 3):
            with self.subTest(version=version):
                database = self.database.with_name(f"order-v{version}.sqlite3")
                if version == 2:
                    schema.create_v2_database(database)
                elif version == 3:
                    schema.create_v3_database(database)
                with closing(InventoryStore(database)) as store, \
                        closing(sqlite3.connect(database, timeout=0)) as competitor:
                    store.add_product("A", "調整用商品", 6, 0)
                    store.receive("A", bottles=20)
                    get_product = store.get_product
                    for expected in (19, 20):
                        statements, reads = [], []

                        def read_locked(code):
                            self.assertTrue(store._connection.in_transaction)
                            # A deferred/read transaction alone must not satisfy this check.
                            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                                competitor.execute("BEGIN IMMEDIATE")
                            product = get_product(code)
                            reads.append((product.stock, len(statements)))
                            return product

                        store._connection.set_trace_callback(statements.append)
                        try:
                            with patch.object(store, "get_product", side_effect=read_locked):
                                if expected == 19:
                                    with self.assertRaises(ConflictError):
                                        store.adjust_stock("A", -3, "OTHER", expected_stock=expected)
                                else:
                                    result = store.adjust_stock("A", -3, "OTHER", expected_stock=expected)
                                    self.assertEqual(result.stock, 17)
                        finally:
                            store._connection.set_trace_callback(None)
                            competitor.rollback()
                        operations = [sql.split()[0] for sql in statements]
                        self.assertEqual(statements[0], "BEGIN IMMEDIATE")
                        self.assertEqual(reads[0][0], 20)
                        self.assertEqual(operations[reads[0][1] - 1], "SELECT")
                        self.assertFalse(store._connection.in_transaction)
                        if expected == 19:
                            self.assertEqual([stock for stock, _ in reads], [20])
                            self.assertEqual(statements[-1], "ROLLBACK")
                            self.assertFalse(set(operations) & {"UPDATE", "INSERT", "DELETE"})
                            self.assertEqual(store.get_product("A").stock, 20)
                            self.assertEqual(store.list_stock_history(kind="adjustment").items, ())
                        else:
                            self.assertEqual([stock for stock, _ in reads], [20, 17])
                            self.assertLessEqual(reads[0][1], operations.index("UPDATE"))
                            self.assertLess(operations.index("UPDATE"), operations.index("INSERT"))
                            self.assertEqual(statements[-1], "COMMIT")
                            self.assertEqual(len(store.list_stock_history(kind="adjustment").items), 1)

    def test_two_connections_with_same_expectation_allow_only_one_adjustment(self):
        barrier = Barrier(2)

        def attempt():
            with closing(InventoryStore(self.database)) as other:
                barrier.wait(timeout=5)
                try:
                    return other.adjust_stock("A", -3, "OTHER", expected_stock=20).stock
                except ConflictError:
                    return "conflict"

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(attempt) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]
        self.assertCountEqual(results, [17, "conflict"])
        self.assertEqual(len(self.store.list_stock_history(kind="adjustment").items), 1)
        self.assert_consistent()

    def test_committed_adjustment_and_both_cancellations_are_visible_to_readonly_reader(self):
        with closing(self.store.open_history_reader()) as reader:
            self.assertEqual(len(reader.list_stock_history().items), 1)
            adjustment = self.store.adjust_stock("A", 2, "OTHER", expected_stock=20)
            latest = reader.list_stock_history().items[0]
            self.assertEqual((latest.kind, latest.quantity_delta), ("adjustment", 2))
            self.assertEqual(reader.get_stock_history(latest.id).stock_after, adjustment.stock)
            self.store.ship("A", 3)
            shipment = reader.list_stock_history().items[0]
            restored = self.store.cancel_shipment(shipment.id)
            latest = reader.list_stock_history().items[0]
            self.assertEqual((latest.kind, latest.reversal_of_id), ("reversal", shipment.id))
            self.assertTrue(reader.get_stock_history(shipment.id).is_cancelled)
            self.assertEqual(reader.get_stock_history(latest.id).stock_after, restored.stock)
            receipt = reader.list_stock_history(kind="receipt").items[0]
            cancelled = self.store.cancel_receipt(receipt.id)
            latest = reader.list_stock_history().items[0]
            self.assertEqual((latest.kind, latest.quantity_delta, latest.reversal_of_id),
                             ("reversal", -20, receipt.id))
            self.assertEqual(reader.get_stock_history(latest.id).stock_after, cancelled.stock)
            self.assertTrue(reader.get_stock_history(receipt.id).is_cancelled)
        self.assert_consistent()

    def test_expected_stock_keeps_history_insert_and_product_update_atomic(self):
        self.store._connection.execute("""
            CREATE TEMP TRIGGER reject_adjustment BEFORE INSERT ON stock_movements
            WHEN NEW.kind = 'adjustment'
            BEGIN SELECT RAISE(ABORT, 'injected failure'); END
        """)
        before = self.snapshot()
        statements = []
        self.store._connection.set_trace_callback(statements.append)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.adjust_stock("A", -3, "DAMAGE", expected_stock=20)
        finally:
            self.store._connection.set_trace_callback(None)
        self.assertEqual(statements[0], "BEGIN IMMEDIATE")
        self.assertTrue(any(sql.startswith("UPDATE") for sql in statements))
        self.assertEqual(statements[-1], "ROLLBACK")
        self.assertNotIn("COMMIT", statements)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.store._connection.in_transaction)
        self.assert_consistent()

    def test_expected_stock_operations_preserve_schema_and_user_version(self):
        connection = self.store._connection
        query = "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        before = connection.execute(query).fetchall()
        self.store.adjust_stock("A", -3, "OTHER", expected_stock=20)
        self.assertEqual(connection.execute(query).fetchall(), before)
        self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
