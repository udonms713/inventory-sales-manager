"""Cancellation and adjustment acceptance tests against disposable SQLite files."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
from time import monotonic
import unittest
from unittest.mock import patch

from inventory import (
    ADJUSTMENT_REASONS, CancellationError, InventoryStore, MAX_INTEGER,
    ValidationError,
)
import schema


WORKSPACE = Path(__file__).resolve().parents[1]
JST = timezone(timedelta(hours=9))


class HistoryOperationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-operations-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "operations.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("A", "商品A", 6, 2)

    def rows(self, table="stock_movements"):
        return [dict(row) for row in self.store._connection.execute(
            f"SELECT * FROM {table} ORDER BY id"
        )]

    def snapshot(self):
        return (self.store.list_products(), self.rows("product_revisions"), self.rows())

    def receipt(self, units=8):
        self.store.receive("A", 0, units)
        return self.rows()[-1]["id"]

    def shipment(self, units=3):
        self.store.ship("A", units)
        return self.rows()[-1]["id"]

    def assert_consistent(self, store=None):
        store = self.store if store is None else store
        for product in store.list_products():
            total = sum(row[0] for row in store._connection.execute(
                "SELECT quantity_delta FROM stock_movements WHERE product_code = ?",
                (product.code,),
            ))
            self.assertEqual(product.stock, total)

    def assert_rejected(self, action, reason_code=None):
        before = self.snapshot()
        with self.assertRaises(ValidationError) as raised:
            action()
        if reason_code is not None:
            self.assertIsInstance(raised.exception, CancellationError)
            self.assertEqual(raised.exception.reason_code, reason_code)
        self.assertEqual(self.snapshot(), before)

    def opening(self):
        revision = self.rows("product_revisions")[-1]
        with self.store._connection:
            cursor = self.store._connection.execute(
                """INSERT INTO stock_movements
                   (product_code, product_revision_id, kind, quantity_delta,
                    business_date, recorded_at)
                   VALUES ('A', ?, 'opening', 0, '2026-10-29', '2026-10-29T00:00:00Z')""",
                (revision["id"],),
            )
        return cursor.lastrowid

    def test_receipt_cancellation_appends_exact_inverse_and_preserves_original(self):
        self.store.receive("A", 2, 1)
        original = self.rows()[0]
        result = self.store.cancel_receipt(original["id"])
        rows = self.rows()
        self.assertEqual(result.stock, 0)
        self.assertEqual(rows[0], original)
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[1]["kind"], rows[1]["quantity_delta"],
                          rows[1]["reversal_of_id"], rows[1]["product_code"]),
                         ("reversal", -13, original["id"], "A"))
        self.assert_consistent()

    def test_shipment_cancellation_appends_exact_inverse_and_preserves_original(self):
        self.receipt()
        original_id = self.shipment()
        original = self.rows()[-1]
        result = self.store.cancel_shipment(original_id)
        rows = self.rows()
        self.assertEqual(result.stock, 8)
        self.assertEqual(rows[1], original)
        self.assertEqual((rows[-1]["kind"], rows[-1]["quantity_delta"],
                          rows[-1]["reversal_of_id"]), ("reversal", 3, original_id))
        self.assert_consistent()

    def test_cancelled_receipt_is_rejected_on_second_attempt(self):
        movement_id = self.receipt()
        self.store.cancel_receipt(movement_id)
        self.assert_rejected(lambda: self.store.cancel_receipt(movement_id),
                             "ALREADY_CANCELLED")

    def test_cancelled_shipment_is_rejected_on_second_attempt(self):
        self.receipt()
        movement_id = self.shipment()
        self.store.cancel_shipment(movement_id)
        self.assert_rejected(lambda: self.store.cancel_shipment(movement_id),
                             "ALREADY_CANCELLED")

    def test_receipt_cancellation_rejects_every_other_history_kind(self):
        receipt_id = self.receipt()
        shipment_id = self.shipment()
        self.store.adjust_stock("A", 1, "OTHER")
        adjustment_id = self.rows()[-1]["id"]
        opening_id = self.opening()
        self.store.cancel_shipment(shipment_id)
        reversal_id = self.rows()[-1]["id"]
        for movement_id, reason in ((shipment_id, "ALREADY_CANCELLED"),
                                    (adjustment_id, "UNSUPPORTED_KIND"),
                                    (opening_id, "OPENING"),
                                    (reversal_id, "REVERSAL")):
            with self.subTest(movement_id=movement_id):
                self.assert_rejected(lambda: self.store.cancel_receipt(movement_id), reason)
        # A non-cancelled shipment must also be refused for its kind.
        shipment_id = self.shipment(1)
        self.assert_rejected(lambda: self.store.cancel_receipt(shipment_id),
                             "UNSUPPORTED_KIND")
        self.assertTrue(self.store.check_cancellation(receipt_id).can_cancel)

    def test_shipment_cancellation_rejects_every_other_history_kind(self):
        receipt_id = self.receipt()
        self.store.adjust_stock("A", 1, "OTHER")
        adjustment_id = self.rows()[-1]["id"]
        opening_id = self.opening()
        shipment_id = self.shipment()
        self.store.cancel_shipment(shipment_id)
        reversal_id = self.rows()[-1]["id"]
        for movement_id, reason in ((receipt_id, "UNSUPPORTED_KIND"),
                                    (adjustment_id, "UNSUPPORTED_KIND"),
                                    (opening_id, "OPENING"),
                                    (reversal_id, "REVERSAL")):
            with self.subTest(movement_id=movement_id):
                self.assert_rejected(lambda: self.store.cancel_shipment(movement_id), reason)

    def test_missing_cancellation_target_is_rejected_without_changes(self):
        for cancel in (self.store.cancel_receipt, self.store.cancel_shipment):
            self.assert_rejected(lambda: cancel(999999), "NOT_FOUND")

    def test_receipt_cancellation_rejects_negative_result(self):
        movement_id = self.receipt()
        self.shipment()
        self.assert_rejected(lambda: self.store.cancel_receipt(movement_id),
                             "NEGATIVE_STOCK")

    def test_shipment_cancellation_rejects_integer_overflow(self):
        self.receipt(MAX_INTEGER)
        movement_id = self.shipment(1)
        self.receipt(1)
        self.assert_rejected(lambda: self.store.cancel_shipment(movement_id),
                             "INTEGER_OVERFLOW")
        self.assert_consistent()

    def test_receipt_cancellation_uses_original_units_after_case_size_change(self):
        self.store.receive("A", 2, 1)
        original = self.rows()[-1]
        self.store.update_product("A", "新版", 12, 4)
        result = self.store.cancel_receipt(original["id"])
        self.assertEqual(result.stock, 0)
        self.assertEqual(self.rows()[-1]["quantity_delta"], -13)
        self.assertEqual(self.rows()[0], original)

    def test_cancellations_and_adjustment_reference_latest_product_revision(self):
        receipt_id = self.receipt()
        shipment_id = self.shipment()
        self.store.update_product("A", "新版", 12, 4)
        self.store.cancel_shipment(shipment_id)
        self.store.cancel_receipt(receipt_id)
        self.store.adjust_stock("A", 1, "INVENTORY_COUNT")
        latest_id = self.rows("product_revisions")[-1]["id"]
        self.assertEqual([row["product_revision_id"] for row in self.rows()[-3:]],
                         [latest_id, latest_id, latest_id])
        self.assert_consistent()

    def test_preflight_success_reports_no_rejection_reason(self):
        receipt_id = self.receipt()
        shipment_id = self.shipment()
        for movement_id, kind in ((shipment_id, "shipment"),):
            for expected in (None, kind):
                result = self.store.check_cancellation(movement_id, expected_kind=expected)
                self.assertTrue(result.can_cancel)
                self.assertIsNone(result.reason_code)
                self.assertIsNone(result.reason)
        self.store.cancel_shipment(shipment_id)
        self.assertTrue(self.store.check_cancellation(receipt_id,
                                                      expected_kind="receipt").can_cancel)

    def test_preflight_returns_all_rejection_codes_and_user_facing_reasons(self):
        receipt_id = self.receipt(MAX_INTEGER)
        shipment_id = self.shipment(1)
        self.receipt(1)
        opening_id = self.opening()
        self.store.adjust_stock("A", -1, "DAMAGE")
        adjustment_id = self.rows()[-1]["id"]
        self.store.cancel_shipment(shipment_id)
        reversal_id = self.rows()[-1]["id"]
        self.shipment(1)
        cases = ((999999, None, "NOT_FOUND"),
                 (shipment_id, None, "ALREADY_CANCELLED"),
                 (opening_id, None, "OPENING"),
                 (reversal_id, None, "REVERSAL"),
                 (adjustment_id, None, "UNSUPPORTED_KIND"),
                 (receipt_id, "shipment", "UNSUPPORTED_KIND"),
                 (receipt_id, None, "NEGATIVE_STOCK"))
        before = self.snapshot()
        for movement_id, expected, code in cases:
            with self.subTest(code=code):
                result = self.store.check_cancellation(movement_id, expected_kind=expected)
                self.assertFalse(result.can_cancel)
                self.assertEqual(result.reason_code, code)
                self.assertIsInstance(result.reason, str)
                self.assertTrue(result.reason.strip())
        self.assertEqual(self.snapshot(), before)

    def test_preflight_reports_integer_overflow(self):
        self.receipt(MAX_INTEGER)
        movement_id = self.shipment(1)
        self.receipt(1)
        result = self.store.check_cancellation(movement_id)
        self.assertFalse(result.can_cancel)
        self.assertEqual(result.reason_code, "INTEGER_OVERFLOW")

    def test_preflight_rejects_unsupported_expected_kind(self):
        movement_id = self.receipt()
        for kind in ("opening", "reversal", "adjustment", "unknown", ""):
            with self.subTest(kind=kind):
                self.assert_rejected(lambda: self.store.check_cancellation(
                    movement_id, expected_kind=kind))

    def test_actual_cancellation_rechecks_stock_after_successful_preflight(self):
        movement_id = self.receipt()
        self.assertTrue(self.store.check_cancellation(movement_id).can_cancel)
        with closing(InventoryStore(self.database)) as other:
            other.ship("A", 1)
        self.assert_rejected(lambda: self.store.cancel_receipt(movement_id),
                             "NEGATIVE_STOCK")

    def test_actual_cancellation_rechecks_reversal_after_successful_preflight(self):
        movement_id = self.receipt()
        self.assertTrue(self.store.check_cancellation(movement_id).can_cancel)
        with closing(InventoryStore(self.database)) as other:
            other.cancel_receipt(movement_id)
        self.assert_rejected(lambda: self.store.cancel_receipt(movement_id),
                             "ALREADY_CANCELLED")

    def test_actual_shipment_cancellation_rechecks_upper_limit_after_preflight(self):
        self.receipt(MAX_INTEGER)
        movement_id = self.shipment(1)
        self.assertTrue(self.store.check_cancellation(movement_id).can_cancel)
        with closing(InventoryStore(self.database)) as other:
            other.receive("A", 0, 1)
        self.assert_rejected(lambda: self.store.cancel_shipment(movement_id),
                             "INTEGER_OVERFLOW")

    def test_adjustment_increases_and_decreases_stock_with_exact_reason_codes(self):
        first = self.store.adjust_stock("A", "+0010", "INVENTORY_COUNT")
        second = self.store.adjust_stock("A", "-003", "DAMAGE")
        self.assertEqual((first.stock, second.stock), (10, 7))
        self.assertEqual([(row["kind"], row["quantity_delta"], row["reason"])
                          for row in self.rows()],
                         [("adjustment", 10, "INVENTORY_COUNT"),
                          ("adjustment", -3, "DAMAGE")])
        self.assert_consistent()

    def test_all_fixed_adjustment_reasons_have_expected_display_names(self):
        self.assertEqual(ADJUSTMENT_REASONS,
                         {"INVENTORY_COUNT": "棚卸差異", "DAMAGE": "破損",
                          "DISPOSAL": "廃棄", "OTHER": "その他"})
        for reason in ADJUSTMENT_REASONS:
            self.store.adjust_stock("A", 1, reason)
            self.assertEqual(self.rows()[-1]["reason"], reason)
        self.assert_consistent()

    def test_zero_adjustment_is_rejected(self):
        for quantity in (0, "0", "+0", "-0", "000"):
            with self.subTest(quantity=quantity):
                self.assert_rejected(lambda: self.store.adjust_stock("A", quantity, "OTHER"))

    def test_missing_unknown_and_return_adjustment_reasons_are_rejected(self):
        for reason in (None, "", " ", "UNKNOWN", "RETURN", "返品", "OTHER:detail"):
            with self.subTest(reason=reason):
                self.assert_rejected(lambda: self.store.adjust_stock("A", 1, reason))

    def test_invalid_signed_adjustment_quantities_are_rejected(self):
        for quantity in (None, True, 1.0, "", " ", "1.5", "１", "--1", "+-1", "1e2"):
            with self.subTest(quantity=quantity):
                self.assert_rejected(lambda: self.store.adjust_stock("A", quantity, "OTHER"))

    def test_adjustment_rejects_out_of_range_values_without_sqlite_overflow(self):
        for quantity in (MAX_INTEGER + 1, str(MAX_INTEGER + 1),
                         -MAX_INTEGER - 1, "-" + "9" * 5000, "9" * 5000):
            with self.subTest(quantity=str(quantity)[:24]):
                self.assert_rejected(lambda: self.store.adjust_stock("A", quantity, "OTHER"))

    def test_adjustment_rejects_negative_result(self):
        self.receipt(2)
        self.assert_rejected(lambda: self.store.adjust_stock("A", -3, "DISPOSAL"))

    def test_adjustment_accepts_zero_balance_and_integer_upper_boundary(self):
        self.store.adjust_stock("A", MAX_INTEGER, "OTHER")
        self.assertEqual(self.store.get_product("A").stock, MAX_INTEGER)
        self.store.adjust_stock("A", -MAX_INTEGER, "DISPOSAL")
        self.assertEqual(self.store.get_product("A").stock, 0)
        self.assert_consistent()

    def test_adjustment_rejects_integer_overflow(self):
        self.receipt(MAX_INTEGER)
        self.assert_rejected(lambda: self.store.adjust_stock("A", 1, "OTHER"))

    def test_adjustment_missing_product_is_rejected(self):
        self.assert_rejected(lambda: self.store.adjust_stock("MISSING", 1, "OTHER"))

    def test_adjustment_has_no_sales_or_receipt_fields(self):
        self.store.adjust_stock("A", 4, "OTHER")
        row = self.rows()[-1]
        self.assertEqual(row["kind"], "adjustment")
        for field in ("sale_unit_price_yen", "purchase_total_yen", "supplier",
                      "receive_cases", "receive_bottles", "case_size_at_receipt",
                      "reversal_of_id"):
            self.assertIsNone(row[field])

    def test_new_history_uses_current_japan_date_and_utc_z_timestamp(self):
        receipt_id = self.receipt()
        shipment_id = self.shipment()
        instants = (datetime(2026, 10, 29, 14, 59, 59, tzinfo=timezone.utc),
                    datetime(2026, 10, 29, 15, 0, 0, tzinfo=timezone.utc))
        actions = (lambda: self.store.cancel_shipment(shipment_id),
                   lambda: self.store.cancel_receipt(receipt_id),
                   lambda: self.store.adjust_stock("A", 1, "OTHER"))
        for index, action in enumerate(actions):
            instant = instants[min(index, 1)]
            with patch("schema.datetime", wraps=datetime) as clock:
                clock.now.return_value = instant
                action()
            row = self.rows()[-1]
            self.assertEqual(row["business_date"], instant.astimezone(JST).date().isoformat())
            self.assertRegex(row["recorded_at"], r"^2026-10-29T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
            self.assertEqual(datetime.fromisoformat(row["recorded_at"].replace("Z", "+00:00")),
                             instant)

    def test_failed_history_insert_rolls_back_cancellation_and_adjustment(self):
        receipt_id = self.receipt()
        shipment_id = self.shipment()
        self.store._connection.execute("""
            CREATE TEMP TRIGGER reject_new_movement BEFORE INSERT ON stock_movements
            BEGIN SELECT RAISE(ABORT, 'injected history failure'); END
        """)
        actions = (lambda: self.store.cancel_shipment(shipment_id),
                   lambda: self.store.adjust_stock("A", 1, "OTHER"))
        for action in actions:
            with self.subTest(action=action):
                before = self.snapshot()
                with self.assertRaises(sqlite3.IntegrityError):
                    action()
                self.assertEqual(self.snapshot(), before)
                self.assertFalse(self.store._connection.in_transaction)
        # Restore the shipped stock through the supported transaction, then
        # inject the same real INSERT failure for receipt cancellation.
        self.store._connection.execute("DROP TRIGGER reject_new_movement")
        self.store.cancel_shipment(shipment_id)
        self.store._connection.execute("""
            CREATE TEMP TRIGGER reject_new_movement BEFORE INSERT ON stock_movements
            BEGIN SELECT RAISE(ABORT, 'injected history failure'); END
        """)
        before = self.snapshot()
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.cancel_receipt(receipt_id)
        self.assertEqual(self.snapshot(), before)
        self.assert_consistent()

    def test_new_history_update_delete_and_replace_remain_forbidden(self):
        receipt_id = self.receipt()
        self.store.cancel_receipt(receipt_id)
        self.store.adjust_stock("A", 2, "OTHER")
        for row in self.rows()[-2:]:
            for sql in ("UPDATE stock_movements SET reason = reason WHERE id = ?",
                        "DELETE FROM stock_movements WHERE id = ?",
                        "INSERT OR REPLACE INTO stock_movements SELECT * FROM stock_movements WHERE id = ?"):
                before = self.snapshot()
                with self.assertRaises(sqlite3.IntegrityError), self.store._connection:
                    self.store._connection.execute(sql, (row["id"],))
                self.assertEqual(self.snapshot(), before)

    def test_lock_timeout_is_busy_without_claiming_already_cancelled(self):
        receipt_id = self.receipt()
        with patch("schema.BUSY_TIMEOUT_MS", 40):
            contender = InventoryStore(self.database)
        self.addCleanup(contender.close)
        actions = (lambda: contender.cancel_receipt(receipt_id),
                   lambda: contender.adjust_stock("A", 1, "OTHER"))
        before = self.snapshot()
        self.store._connection.execute("BEGIN IMMEDIATE")
        started = monotonic()
        try:
            for action in actions:
                with self.assertRaises(schema.DatabaseBusyError) as raised:
                    action()
                self.assertEqual(str(raised.exception), schema.DB_BUSY_MESSAGE)
                self.assertNotIn("database is locked", str(raised.exception))
                self.assertNotIn("取消済み", str(raised.exception))
                self.assertFalse(contender._connection.in_transaction)
        finally:
            self.store._connection.rollback()
        self.assertLess(monotonic() - started, 2)
        self.assertEqual(self.snapshot(), before)

    def test_preflight_exclusive_lock_timeout_is_busy(self):
        receipt_id = self.receipt()
        with patch("schema.BUSY_TIMEOUT_MS", 40):
            contender = InventoryStore(self.database)
        self.addCleanup(contender.close)
        self.store._connection.execute("BEGIN EXCLUSIVE")
        try:
            with self.assertRaises(schema.DatabaseBusyError) as raised:
                contender.check_cancellation(receipt_id)
            self.assertEqual(str(raised.exception), schema.DB_BUSY_MESSAGE)
        finally:
            self.store._connection.rollback()

    def test_commit_lock_timeout_rolls_back_stock_and_cancellation_history(self):
        receipt_id = self.receipt()
        with patch("schema.BUSY_TIMEOUT_MS", 40):
            contender = InventoryStore(self.database)
        self.addCleanup(contender.close)
        before = self.snapshot()
        self.store._connection.execute("BEGIN")
        self.store._connection.execute("SELECT * FROM products").fetchall()
        try:
            with self.assertRaises(schema.DatabaseBusyError):
                contender.cancel_receipt(receipt_id)
            self.assertFalse(contender._connection.in_transaction)
        finally:
            self.store._connection.rollback()
        self.assertEqual(self.snapshot(), before)
        self.assert_consistent()

    def test_schema_and_user_version_are_unchanged_by_operations(self):
        before = self.store._connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        receipt_id = self.receipt()
        shipment_id = self.shipment()
        self.store.cancel_shipment(shipment_id)
        self.store.cancel_receipt(receipt_id)
        self.store.adjust_stock("A", 1, "OTHER")
        after = self.store._connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        self.assertEqual(after, before)
        self.assertEqual(self.store._connection.execute("PRAGMA user_version").fetchone()[0], 1)

    def concurrent_cancellation_rounds(self, kind):
        for iteration in range(20):
            with self.subTest(kind=kind, iteration=iteration):
                database = self.directory / f"parallel-{kind}-{iteration}.sqlite3"
                with closing(InventoryStore(database)) as setup:
                    setup.add_product("RACE", "並行取消用", 6, 0)
                    setup.receive("RACE", 2, 0)
                    if kind == "shipment":
                        setup.ship("RACE", 4)
                    movement_id = setup._connection.execute(
                        "SELECT MAX(id) FROM stock_movements"
                    ).fetchone()[0]
                barrier = Barrier(2)

                def attempt():
                    with closing(InventoryStore(database)) as connection:
                        barrier.wait(timeout=5)
                        cancel = (connection.cancel_receipt if kind == "receipt"
                                  else connection.cancel_shipment)
                        try:
                            return ("success", cancel(movement_id).stock)
                        except CancellationError as exc:
                            return ("rejected", exc.reason_code)

                with ThreadPoolExecutor(max_workers=2) as executor:
                    futures = [executor.submit(attempt) for _ in range(2)]
                    results = [future.result(timeout=10) for future in futures]
                self.assertEqual(sum(result[0] == "success" for result in results), 1)
                self.assertEqual([result[1] for result in results if result[0] == "rejected"],
                                 ["ALREADY_CANCELLED"])
                expected_stock = 0 if kind == "receipt" else 12
                with closing(InventoryStore(database)) as verification:
                    reversals = verification._connection.execute(
                        "SELECT quantity_delta, reversal_of_id FROM stock_movements WHERE kind = 'reversal'"
                    ).fetchall()
                    self.assertEqual([tuple(row) for row in reversals],
                                     [(-12 if kind == "receipt" else 4, movement_id)])
                    self.assertEqual(verification.get_product("RACE").stock, expected_stock)
                    self.assert_consistent(verification)

    def test_twenty_independent_simultaneous_receipt_cancellations(self):
        self.concurrent_cancellation_rounds("receipt")

    def test_twenty_independent_simultaneous_shipment_cancellations(self):
        self.concurrent_cancellation_rounds("shipment")


if __name__ == "__main__":
    unittest.main()
