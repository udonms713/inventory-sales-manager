"""History acceptance checks using only disposable SQLite files."""

from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from inventory import ConflictError, InventoryStore, MAX_INTEGER, ValidationError
from schema import current_timestamps


WORKSPACE = Path(__file__).resolve().parents[1]
JST = timezone(timedelta(hours=9))


class HistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-history-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "history-test.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)

    def register(self, code="HIST01", name="履歴用商品"):
        return self.store.add_product(code, name, "6", "5")

    def rows(self, table):
        return [dict(row) for row in self.store._connection.execute(
            f"SELECT * FROM {table} ORDER BY id"
        )]

    def snapshot(self):
        return (self.store.list_products(), self.rows("product_revisions"),
                self.rows("stock_movements"))

    def insert_movement(self, **overrides):
        revision = self.rows("product_revisions")[-1]
        values = {
            "product_code": revision["product_code"],
            "product_revision_id": revision["id"],
            "kind": "opening",
            "quantity_delta": 0,
            "business_date": "2026-10-29",
            "recorded_at": "2026-10-29T00:00:00Z",
        }
        values.update(overrides)
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        return self.store._connection.execute(
            f"INSERT INTO stock_movements ({columns}) VALUES ({placeholders})",
            tuple(values.values()),
        )

    def reject_history_inserts(self, table):
        self.store._connection.execute(f"""
            CREATE TEMP TRIGGER reject_history_insert BEFORE INSERT ON {table}
            BEGIN SELECT RAISE(ABORT, 'injected history failure'); END
        """)

    def assert_rejected_without_history(self, action, exception=ValidationError):
        before = self.snapshot()
        with self.assertRaises(exception):
            action()
        self.assertEqual(self.snapshot(), before)

    def test_registration_records_normalized_master_snapshot(self):
        product = self.store.add_product("HIST01", " 履歴用商品 ", "06", "05")
        rows = self.rows("product_revisions")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(
            (row["product_code"], row["operation"], row["name"],
             row["case_size"], row["reorder_point"]),
            (product.code, "create", product.name, product.case_size, product.reorder_point),
        )
        self.assertEqual(self.rows("stock_movements"), [])
        self.assertEqual(product.stock, 0)

    def test_master_update_records_new_snapshot_without_changing_prior_version(self):
        original = self.register()
        first = self.rows("product_revisions")[0]
        self.store.receive(original.code, "1", "2")
        updated = self.store.update_product(original.code, "変更後商品", "12", "7")
        rows = self.rows("product_revisions")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], first)
        self.assertEqual(
            (rows[1]["operation"], rows[1]["name"], rows[1]["case_size"],
             rows[1]["reorder_point"], updated.stock),
            ("update", "変更後商品", 12, 7, 8),
        )

    def test_normalized_unchanged_update_does_not_add_history(self):
        original = self.register()
        self.store.receive(original.code, "0", "2")
        before = self.snapshot()
        result = self.store.update_product(original.code, " 履歴用商品 ", "006", " 05 ")
        self.assertEqual(result, before[0][0])
        self.assertEqual(self.snapshot(), before)

    def test_receipt_records_signed_quantity_input_breakdown_and_master_version(self):
        self.register()
        self.store.receive("HIST01", "02", "03")
        rows = self.rows("stock_movements")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(
            (row["product_code"], row["kind"], row["quantity_delta"],
             row["receive_cases"], row["receive_bottles"], row["case_size_at_receipt"]),
            ("HIST01", "receipt", 15, 2, 3, 6),
        )
        self.assertEqual(row["product_revision_id"], self.rows("product_revisions")[0]["id"])
        for field in ("reversal_of_id", "supplier", "purchase_total_yen", "sale_unit_price_yen"):
            self.assertIsNone(row[field])

    def test_blank_receipt_components_are_recorded_as_zero(self):
        self.register()
        self.store.receive("HIST01", "", "2")
        self.store.receive("HIST01", "1", " ")
        self.assertEqual(
            [(row["receive_cases"], row["receive_bottles"], row["quantity_delta"])
             for row in self.rows("stock_movements")],
            [(0, 2, 2), (1, 0, 6)],
        )

    def test_shipment_records_negative_quantity_and_current_master_version(self):
        self.register()
        self.store.receive("HIST01", "1", "2")
        self.store.update_product("HIST01", "変更後商品", "12", "7")
        product = self.store.ship("HIST01", "3")
        row = self.rows("stock_movements")[-1]
        self.assertEqual((row["kind"], row["quantity_delta"], product.stock), ("shipment", -3, 5))
        self.assertEqual(row["product_revision_id"], self.rows("product_revisions")[-1]["id"])
        self.assertIsNone(row["sale_unit_price_yen"])

    def test_old_receipt_breakdown_survives_case_size_change(self):
        self.register()
        self.store.receive("HIST01", "1", "2")
        first = self.rows("stock_movements")[0]
        self.store.update_product("HIST01", "履歴用商品", "12", "5")
        self.store.receive("HIST01", "1", "2")
        rows = self.rows("stock_movements")
        self.assertEqual(rows[0], first)
        self.assertEqual(
            [(row["quantity_delta"], row["receive_cases"], row["receive_bottles"],
              row["case_size_at_receipt"]) for row in rows],
            [(8, 1, 2, 6), (14, 1, 2, 12)],
        )
        self.assertNotEqual(rows[0]["product_revision_id"], rows[1]["product_revision_id"])

    def test_stock_equals_history_sum_for_each_product_after_mixed_operations(self):
        self.register()
        self.register("HIST02", "別商品")
        self.register("HIST03", "在庫ゼロ商品")
        self.store.receive("HIST01", "2", "1")
        self.store.ship("HIST01", "5")
        self.store.update_product("HIST01", "変更後商品", "12", "0")
        self.store.receive("HIST01", "1", "0")
        self.store.receive("HIST02", "0", "3")
        self.store.ship("HIST02", "3")
        for product in self.store.list_products():
            with self.subTest(code=product.code):
                total = sum(row["quantity_delta"] for row in self.rows("stock_movements")
                            if row["product_code"] == product.code)
                self.assertEqual(product.stock, total)

    def test_history_records_have_utc_z_timestamps_and_japan_business_date(self):
        before = datetime.now(timezone.utc)
        self.register()
        self.store.receive("HIST01", "1", "0")
        after = datetime.now(timezone.utc)
        for row in self.rows("product_revisions") + self.rows("stock_movements"):
            with self.subTest(recorded_at=row["recorded_at"]):
                self.assertRegex(row["recorded_at"],
                                 r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
                recorded = datetime.fromisoformat(row["recorded_at"][:-1] + "+00:00")
                self.assertLessEqual(before.replace(microsecond=0), recorded)
                self.assertLessEqual(recorded, after)
                self.assertEqual(row["business_date"], recorded.astimezone(JST).date().isoformat())

    def test_business_date_changes_at_japan_midnight_independently_of_host_timezone(self):
        instants = (
            (datetime(2026, 10, 29, 14, 59, 59, 999999, tzinfo=timezone.utc),
             "2026-10-29", "2026-10-29T14:59:59.999999Z"),
            (datetime(2026, 10, 29, 15, 0, 0, tzinfo=timezone.utc),
             "2026-10-30", "2026-10-29T15:00:00.000000Z"),
        )
        for instant, business_date, recorded_at in instants:
            with self.subTest(instant=instant):
                with patch("schema.datetime", wraps=datetime) as clock:
                    clock.now.return_value = instant
                    self.assertEqual(current_timestamps(), (business_date, recorded_at))
                    clock.now.assert_called_once_with(timezone.utc)

    def test_history_update_and_delete_are_rejected_even_when_values_are_unchanged(self):
        self.register()
        self.store.receive("HIST01", "1", "0")
        for table, field in (("product_revisions", "name"), ("stock_movements", "reason")):
            for statement in (f"UPDATE {table} SET {field} = {field}", f"DELETE FROM {table}"):
                with self.subTest(statement=statement):
                    before = self.snapshot()
                    with self.assertRaises(sqlite3.IntegrityError):
                        with self.store._connection:
                            self.store._connection.execute(statement)
                    self.assertEqual(self.snapshot(), before)

    def test_zero_movement_is_only_allowed_for_opening(self):
        self.register()
        with self.store._connection:
            self.insert_movement()
        self.assertEqual(self.rows("stock_movements")[0]["quantity_delta"], 0)
        for kind in ("receipt", "shipment", "adjustment", "reversal"):
            with self.subTest(kind=kind):
                before = self.rows("stock_movements")
                with self.assertRaises(sqlite3.IntegrityError):
                    with self.store._connection:
                        self.insert_movement(kind=kind)
                self.assertEqual(self.rows("stock_movements"), before)

    def test_duplicate_opening_is_rejected_by_database_constraint(self):
        self.register()
        with self.store._connection:
            self.insert_movement()
        before = self.rows("stock_movements")
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store._connection:
                self.insert_movement(quantity_delta=2)
        self.assertEqual(self.rows("stock_movements"), before)

    def test_foreign_keys_are_enabled_for_every_store_connection(self):
        self.register()
        other = InventoryStore(self.database)
        self.addCleanup(other.close)
        for store in (self.store, other):
            with self.subTest(connection=id(store)):
                self.assertEqual(store._connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                with self.assertRaises(sqlite3.IntegrityError):
                    with store._connection:
                        store._connection.execute("""
                            INSERT INTO stock_movements
                            (product_code, product_revision_id, kind, quantity_delta,
                             business_date, recorded_at)
                            VALUES ('MISSING', 999999, 'opening', 0,
                                    '2026-10-29', '2026-10-29T00:00:00Z')
                        """)
        self.assertEqual(self.rows("stock_movements"), [])

    def test_optional_money_accepts_null_zero_and_integer_yen_only(self):
        self.register()
        with self.store._connection:
            self.insert_movement(purchase_total_yen=0, sale_unit_price_yen=100)
        row = self.rows("stock_movements")[0]
        self.assertEqual((row["purchase_total_yen"], row["sale_unit_price_yen"]), (0, 100))
        for field in ("purchase_total_yen", "sale_unit_price_yen"):
            for value in (-1, 1.5):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(sqlite3.IntegrityError):
                        with self.store._connection:
                            self.insert_movement(kind="adjustment", quantity_delta=1,
                                                 reason="テスト", **{field: value})

    def test_failed_registration_history_insert_rolls_back_product(self):
        self.reject_history_inserts("product_revisions")
        self.assert_rejected_without_history(self.register, (sqlite3.Error, ValidationError))
        other = InventoryStore(self.database)
        self.addCleanup(other.close)
        self.assertEqual(other.list_products(), [])

    def test_failed_update_history_insert_rolls_back_master_fields(self):
        self.register()
        self.reject_history_inserts("product_revisions")
        self.assert_rejected_without_history(
            lambda: self.store.update_product("HIST01", "保存失敗", "12", "7"),
            (sqlite3.Error, ValidationError),
        )
        other = InventoryStore(self.database)
        self.addCleanup(other.close)
        self.assertEqual(other.list_products(), self.store.list_products())

    def test_failed_receipt_history_insert_rolls_back_stock(self):
        self.register()
        self.reject_history_inserts("stock_movements")
        self.assert_rejected_without_history(
            lambda: self.store.receive("HIST01", "1", "2"), sqlite3.Error,
        )
        other = InventoryStore(self.database)
        self.addCleanup(other.close)
        self.assertEqual(other.get_product("HIST01").stock, 0)

    def test_failed_shipment_history_insert_rolls_back_stock(self):
        self.register()
        self.store.receive("HIST01", "1", "2")
        self.reject_history_inserts("stock_movements")
        self.assert_rejected_without_history(lambda: self.store.ship("HIST01", "3"), sqlite3.Error)
        other = InventoryStore(self.database)
        self.addCleanup(other.close)
        self.assertEqual(other.get_product("HIST01").stock, 8)

    def test_product_write_failures_do_not_create_history(self):
        self.register()
        self.store.receive("HIST01", "1", "2")
        self.store._connection.execute("""
            CREATE TEMP TRIGGER reject_product_write BEFORE UPDATE ON products
            BEGIN SELECT RAISE(ABORT, 'injected product failure'); END
        """)
        actions = (
            lambda: self.store.update_product("HIST01", "保存失敗", "12", "7"),
            lambda: self.store.receive("HIST01", "1", "2"),
            lambda: self.store.ship("HIST01", "3"),
        )
        for index, action in enumerate(actions):
            with self.subTest(action=index):
                self.assert_rejected_without_history(action, sqlite3.Error)

    def test_parallel_stock_operations_commit_one_history_per_successful_operation(self):
        self.register()
        self.store.receive("HIST01", "0", "40")
        barrier = Barrier(2)

        def move_stock():
            connection = InventoryStore(self.database)
            try:
                barrier.wait(timeout=10)
                for _ in range(10):
                    connection.receive("HIST01", "0", "1")
                    connection.ship("HIST01", "1")
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(move_stock) for _ in range(2)]
            for future in futures:
                future.result(timeout=20)
        rows = self.rows("stock_movements")
        self.assertEqual(len(rows), 41)
        self.assertEqual(sum(row["quantity_delta"] for row in rows), 40)
        self.assertEqual(self.store.get_product("HIST01").stock, 40)

    def test_rejected_inputs_and_insufficient_stock_do_not_add_any_history(self):
        self.register()
        self.store.receive("HIST01", "1", "2")
        actions = (
            lambda: self.store.add_product("HIST01", "重複", "6", "5"),
            lambda: self.store.add_product("NEW", "", "6", "5"),
            lambda: self.store.update_product("HIST01", "", "6", "5"),
            lambda: self.store.receive("HIST01", "", ""),
            lambda: self.store.receive("HIST01", "-1", "0"),
            lambda: self.store.ship("HIST01", "0"),
            lambda: self.store.ship("HIST01", "9"),
            lambda: self.store.receive("HIST01", str(MAX_INTEGER), "0"),
            lambda: self.store.ship("MISSING", "1"),
        )
        for index, action in enumerate(actions):
            with self.subTest(action=index):
                self.assert_rejected_without_history(action)

    def test_stale_product_and_case_size_conflicts_do_not_add_history(self):
        stale = self.register()
        self.store.update_product(stale.code, "別画面の更新", "12", "7")
        self.assert_rejected_without_history(
            lambda: self.store.update_product(stale.code, "古い画面の保存", "6", "5",
                                               expected_product=stale), ConflictError,
        )
        self.assert_rejected_without_history(
            lambda: self.store.receive(stale.code, "1", "2", expected_case_size=6), ConflictError,
        )


if __name__ == "__main__":
    unittest.main()
