"""Independent-review regressions using dedicated temporary SQLite databases."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import tkinter as tk
import unittest
from unittest.mock import patch

from app import InventoryApp
from inventory import ConflictError, InventoryStore, MAX_INTEGER, ValidationError


WORKSPACE = Path(__file__).resolve().parents[1]
EDIT_CONFLICT = "他の画面で更新されています。最新の情報を読み込み直してください"
CASE_CONFLICT = "商品情報が更新されています。最新のケース入数を確認してください"
SAVED_REFRESH_FAILED = "保存は完了しました。一覧の更新に失敗したため、再読み込みしてください"


class TemporaryDatabaseCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-regression-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "inventory.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        from tests.legacy_products import seed_legacy_product
        seed_legacy_product(self.store, "REG-001", "確認用商品", 6, 5)

    def second_store(self):
        other = InventoryStore(self.database)
        self.addCleanup(other.close)
        return other


class InventoryRegressionTests(TemporaryDatabaseCase):
    def test_stale_product_edit_from_another_connection_is_rejected(self):
        other = self.second_store()
        for field in ("name", "case_size", "reorder_point", "stock"):
            with self.subTest(changed_field=field):
                loaded = self.store.get_product("REG-001")
                if field == "stock":
                    other.receive("REG-001", "0", "1")
                else:
                    other.update_product(
                        "REG-001",
                        loaded.name + "変更" if field == "name" else loaded.name,
                        loaded.case_size + 1 if field == "case_size" else loaded.case_size,
                        loaded.reorder_point + 1 if field == "reorder_point" else loaded.reorder_point,
                        expected_product=other.get_product("REG-001"),
                    )
                before = other.list_products()
                with self.assertRaises(ConflictError) as raised:
                    self.store.update_product(
                        "REG-001", "古い画面の保存", "24", "10", expected_product=loaded
                    )
                self.assertEqual(str(raised.exception), EDIT_CONFLICT)
                self.assertEqual(self.store.list_products(), before)
                self.assertEqual(other.list_products(), before)

    def test_simultaneous_edits_with_same_snapshot_have_one_winner(self):
        loaded = self.store.get_product("REG-001")
        barrier = Barrier(2)

        def edit(name):
            connection = InventoryStore(self.database)
            try:
                barrier.wait(timeout=10)
                try:
                    return connection.update_product(
                        "REG-001", name, "12", "9", expected_product=loaded
                    ).name
                except ConflictError:
                    return "conflict"
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(edit, name) for name in ("画面A", "画面B")]
            results = [future.result(timeout=20) for future in futures]
        self.assertEqual(results.count("conflict"), 1)
        winner = next(result for result in results if result != "conflict")
        product = self.store.get_product("REG-001")
        self.assertEqual((product.name, product.case_size, product.reorder_point, product.stock),
                         (winner, 12, 9, 0))

    def test_matching_product_snapshot_allows_normal_edit(self):
        loaded = self.store.get_product("REG-001")
        edited = self.store.update_product(
            "REG-001", "変更後商品", "12", "0", expected_product=loaded
        )
        self.assertEqual((edited.name, edited.case_size, edited.reorder_point, edited.stock),
                         ("変更後商品", 12, 0, 0))

    def test_changed_case_size_from_another_connection_rejects_receipt(self):
        loaded = self.store.get_product("REG-001")
        other = self.second_store()
        other.update_product("REG-001", loaded.name, "12", "5", expected_product=loaded)
        before = other.list_products()
        for cases, units in (("1", "2"), ("0", "2")):
            with self.subTest(cases=cases, units=units):
                with self.assertRaises(ConflictError) as raised:
                    self.store.receive(
                        "REG-001", cases, units, expected_case_size=loaded.case_size
                    )
                self.assertEqual(str(raised.exception), CASE_CONFLICT)
                self.assertEqual(self.store.list_products(), before)
                self.assertEqual(other.list_products(), before)
        received = self.store.receive("REG-001", "1", "2", expected_case_size=12)
        self.assertEqual(received.stock, 14)

    def test_case_size_cannot_change_between_receipt_check_and_stock_update(self):
        competing = sqlite3.connect(self.database, timeout=0)
        self.addCleanup(competing.close)
        original_get = self.store.get_product
        attempted = False

        def get_during_receipt(code):
            nonlocal attempted
            product = original_get(code)
            if not attempted:
                attempted = True
                with self.assertRaises(sqlite3.OperationalError) as raised:
                    with competing:
                        competing.execute(
                            "UPDATE products SET case_size = 12 WHERE code = ?", (code,)
                        )
                self.assertIn("locked", str(raised.exception).lower())
            return product

        with patch.object(self.store, "get_product", side_effect=get_during_receipt):
            received = self.store.receive("REG-001", "1", "2", expected_case_size=6)
        self.assertTrue(attempted)
        self.assertEqual((received.stock, received.case_size), (8, 6))
        with competing:
            competing.execute("UPDATE products SET case_size = 12 WHERE code = 'REG-001'")
        self.assertEqual(self.store.get_product("REG-001").case_size, 12)

    def test_errors_after_actual_writes_roll_back_product_and_stock(self):
        self.store.receive("REG-001", "0", "10")
        other = self.second_store()
        for operation in ("edit", "receive", "ship"):
            with self.subTest(operation=operation):
                before = self.store.get_product("REG-001")
                original_get = self.store.get_product
                observed_write = False

                def fail_after_write(code):
                    nonlocal observed_write
                    current = original_get(code)
                    if current != before:
                        observed_write = True
                        raise sqlite3.OperationalError("injected failure after UPDATE")
                    return current

                with patch.object(self.store, "get_product", side_effect=fail_after_write):
                    with self.assertRaises(sqlite3.OperationalError):
                        if operation == "edit":
                            self.store.update_product(
                                "REG-001", "保存失敗", "12", "9", expected_product=before
                            )
                        elif operation == "receive":
                            self.store.receive("REG-001", "1", "2", expected_case_size=6)
                        else:
                            self.store.ship("REG-001", "3")
                self.assertTrue(observed_write)
                self.assertEqual(self.store.get_product("REG-001"), before)
                self.assertEqual(other.get_product("REG-001"), before)

    def test_invalid_quantity_messages_use_the_correct_minimum(self):
        checks = (
            ("ケース入数", 1, lambda value: self.store.add_product("NEW", "商品", value, "0")),
            ("発注点", 0, lambda value: self.store.add_product("NEW", "商品", "6", value)),
            ("入荷ケース数", 0, lambda value: self.store.receive("REG-001", value, "1")),
            ("入荷数量", 0, lambda value: self.store.receive("REG-001", "0", value)),
            ("出荷数量", 1, lambda value: self.store.ship("REG-001", value)),
        )
        before = self.store.list_products()
        for label, minimum, action in checks:
            invalid = ("-1", -1, "1.5", True, "abc") + (("0", 0, "") if minimum else ())
            for value in invalid:
                with self.subTest(field=label, value=value):
                    with self.assertRaises(ValidationError) as raised:
                        action(value)
                    self.assertEqual(str(raised.exception),
                                     f"{label}は{minimum}以上の半角整数で入力してください。")
                    self.assertNotIn(str(MAX_INTEGER), str(raised.exception))
                    self.assertEqual(self.store.list_products(), before)

    def test_too_large_quantities_have_no_internal_limit_in_message(self):
        actions = (
            lambda value: self.store.add_product("NEW", "商品", value, "0"),
            lambda value: self.store.add_product("NEW", "商品", "6", value),
            lambda value: self.store.receive("REG-001", value, "0"),
            lambda value: self.store.receive("REG-001", "0", value),
            lambda value: self.store.ship("REG-001", value),
        )
        before = self.store.list_products()
        for index, action in enumerate(actions):
            for value in (MAX_INTEGER + 1, str(MAX_INTEGER + 1), "9" * 5000):
                with self.subTest(field=index, input_type=type(value).__name__, digits=len(str(value))):
                    with self.assertRaises(ValidationError) as raised:
                        action(value)
                    self.assertEqual(str(raised.exception), "数量が大きすぎます")
                    self.assertEqual(self.store.list_products(), before)

    def test_converted_and_accumulated_stock_overflow_is_rejected(self):
        before = self.store.list_products()
        with self.assertRaises(ValidationError) as raised:
            self.store.receive("REG-001", str(MAX_INTEGER), "0", expected_case_size=6)
        self.assertEqual(str(raised.exception), "数量が大きすぎます")
        self.assertEqual(self.store.list_products(), before)
        self.store.receive("REG-001", "0", "1", expected_case_size=6)
        before = self.store.list_products()
        with self.assertRaises(ValidationError) as raised:
            self.store.receive("REG-001", "0", str(MAX_INTEGER), expected_case_size=6)
        self.assertEqual(str(raised.exception), "数量が大きすぎます")
        self.assertEqual(self.store.list_products(), before)


class InventoryAppRegressionTests(TemporaryDatabaseCase):
    def setUp(self):
        super().setUp()
        error_patch = patch("app.messagebox.showerror")
        self.showerror = error_patch.start()
        self.addCleanup(error_patch.stop)
        success_patch = patch("app.messagebox.showinfo")
        self.showinfo = success_patch.start()
        self.addCleanup(success_patch.stop)
        try:
            self.app = InventoryApp(self.store)
        except tk.TclError as exc:
            if "no display name" in str(exc).lower() or "connect to display" in str(exc).lower():
                self.skipTest(f"Tk display unavailable: {exc}")
            raise
        self.app.withdraw()
        self.addCleanup(self.app.destroy)
        self.app.tree.selection_set("REG-001")
        self.pump_events()

    def pump_events(self):
        self.app.update_idletasks()
        self.app.update()

    def assert_message(self, expected):
        self.assertEqual(self.app.status_var.get(), expected)
        self.assertEqual(self.showerror.call_args.args[1], expected)

    def assert_quantities_empty(self):
        for variable in (self.app.receive_cases_var, self.app.receive_units_var,
                         self.app.ship_quantity_var):
            self.assertEqual(variable.get(), "")

    def test_stale_edit_shows_conflict_and_reloads_latest_product(self):
        loaded = self.store.get_product("REG-001")
        other = self.second_store()
        latest = other.update_product(
            "REG-001", "別画面の商品", "12", "9", expected_product=loaded
        )
        self.app.name_var.set("古い画面の編集")
        self.app.save_button.invoke()
        self.pump_events()
        self.assert_message(EDIT_CONFLICT)
        self.assertEqual(self.store.list_products(), [latest])
        self.assertEqual(self.app.name_var.get(), latest.name)
        self.assertEqual(self.app.case_size_var.get(), "12")
        self.assertEqual(self.app.reorder_point_var.get(), "9")
        self.assertEqual(self.app.tree.set("REG-001", "case_size"), "12")
        self.app.name_var.set("再読込後の編集")
        self.app.save_button.invoke()
        self.pump_events()
        self.assertEqual(self.store.get_product("REG-001").name, "再読込後の編集")
        self.assertEqual(self.showerror.call_count, 1)

    def test_changed_case_size_rejects_receipt_and_reloads_latest_information(self):
        loaded = self.store.get_product("REG-001")
        other = self.second_store()
        latest = other.update_product(
            "REG-001", loaded.name, "12", "9", expected_product=loaded
        )
        self.app.receive_cases_var.set("1")
        self.app.receive_units_var.set("2")
        self.app.receive_button.invoke()
        self.pump_events()
        self.assert_message(CASE_CONFLICT)
        self.assertEqual(self.store.list_products(), [latest])
        self.assertEqual(self.app.case_size_var.get(), "12")
        self.assertEqual(self.app.reorder_point_var.get(), "9")
        self.assertIn("ケース入数 12 個", self.app.stock_var.get())
        self.app.receive_cases_var.set("1")
        self.app.receive_button.invoke()
        self.pump_events()
        self.assertEqual(self.store.get_product("REG-001").stock, 12)
        self.assertEqual(self.showerror.call_count, 1)

    def test_conflict_reloads_product_even_if_new_name_no_longer_matches_search(self):
        self.app.search_var.set("確認用")
        self.pump_events()
        loaded = self.store.get_product("REG-001")
        other = self.second_store()
        latest = other.update_product(
            "REG-001", "別の名前", "12", "9", expected_product=loaded
        )
        self.app.name_var.set("古い画面の編集")
        self.app.save_button.invoke()
        self.pump_events()
        self.assert_message(EDIT_CONFLICT)
        self.assertEqual(self.store.get_product("REG-001"), latest)
        self.assertEqual(self.app.search_var.get(), "")
        self.assertEqual(self.app.tree.selection(), ("REG-001",))
        self.assertEqual(self.app.name_var.get(), latest.name)
        self.assertEqual(self.app.case_size_var.get(), "12")
        self.assertEqual(self.app.reorder_point_var.get(), "9")

    def test_receipt_uses_loaded_case_size_instead_of_unsaved_edit(self):
        self.app.case_size_var.set("12")
        self.app.receive_cases_var.set("1")
        self.app.receive_button.invoke()
        self.pump_events()
        product = self.store.get_product("REG-001")
        self.assertEqual((product.case_size, product.stock), (6, 6))
        self.showerror.assert_not_called()

    def assert_saved_movement_survives_refresh_failure(self, operation):
        if operation == "receive":
            self.app.receive_cases_var.set("1")
            self.app.receive_units_var.set("2")
            button = self.app.receive_button
            expected_stock = 8
        else:
            self.store.receive("REG-001", "1", "2")
            self.app.refresh_products()
            self.pump_events()
            self.app.ship_quantity_var.set("3")
            button = self.app.ship_button
            expected_stock = 5

        def fail_listing(*_args, **_kwargs):
            self.assertEqual(self.store.get_product("REG-001").stock, expected_stock)
            self.assert_quantities_empty()
            raise sqlite3.OperationalError("injected list failure after commit")

        with patch.object(self.store, "list_products", side_effect=fail_listing) as listing:
            button.invoke()
            self.pump_events()
            listing.assert_called_once()
        self.assertEqual(self.store.get_product("REG-001").stock, expected_stock)
        self.assert_quantities_empty()
        self.assert_message(SAVED_REFRESH_FAILED)
        button.invoke()
        self.pump_events()
        self.assertEqual(self.store.get_product("REG-001").stock, expected_stock)
        self.app.refresh_products()
        self.pump_events()
        self.assertEqual(self.app.tree.set("REG-001", "stock"), str(expected_stock))

    def test_receipt_saved_before_list_failure_clears_inputs_and_cannot_resubmit(self):
        self.assert_saved_movement_survives_refresh_failure("receive")

    def test_shipment_saved_before_list_failure_clears_inputs_and_cannot_resubmit(self):
        self.assert_saved_movement_survives_refresh_failure("ship")

    def test_failed_database_save_preserves_existing_data_and_entered_quantities(self):
        self.store.receive("REG-001", "1", "2")
        self.app.refresh_products()
        self.pump_events()
        connection = sqlite3.connect(self.database)
        self.addCleanup(connection.close)
        with connection:
            connection.execute("""
                CREATE TRIGGER reject_test_update BEFORE UPDATE ON products
                BEGIN SELECT RAISE(ABORT, 'injected save failure'); END
            """)
        before = self.store.list_products()
        for operation in ("receive", "ship"):
            with self.subTest(operation=operation):
                self.app.receive_cases_var.set("1")
                self.app.receive_units_var.set("2")
                self.app.ship_quantity_var.set("3")
                previous_errors = self.showerror.call_count
                button = self.app.receive_button if operation == "receive" else self.app.ship_button
                with patch.object(self.store, "list_products", wraps=self.store.list_products) as listing:
                    button.invoke()
                    self.pump_events()
                    listing.assert_not_called()
                self.assertEqual(self.store.list_products(), before)
                self.assertEqual(self.app.tree.set("REG-001", "stock"), "8")
                self.assertEqual(self.app.receive_cases_var.get(), "1")
                self.assertEqual(self.app.receive_units_var.get(), "2")
                self.assertEqual(self.app.ship_quantity_var.get(), "3")
                self.assertEqual(self.showerror.call_count, previous_errors + 1)
                self.assertNotEqual(self.app.status_var.get(), SAVED_REFRESH_FAILED)


if __name__ == "__main__":
    unittest.main()
