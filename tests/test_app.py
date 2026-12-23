"""Exercise Tkinter button wiring against an isolated temporary database.

These checks inspect widget state; they do not replace visual acceptance checks.
"""

from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from app import InventoryApp
from inventory import InventoryStore


WORKSPACE = Path(__file__).resolve().parents[1]


class InventoryAppTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix=".test-app-", dir=WORKSPACE
        )
        self.addCleanup(self.temporary_directory.cleanup)
        database = Path(self.temporary_directory.name) / "inventory.sqlite3"
        self.store = InventoryStore(database)
        self.addCleanup(self.store.close)
        error_patch = patch("app.messagebox.showerror")
        self.showerror = error_patch.start()
        self.addCleanup(error_patch.stop)
        success_patch = patch("app.messagebox.showinfo")
        self.showinfo = success_patch.start()
        self.addCleanup(success_patch.stop)
        try:
            self.app = InventoryApp(self.store)
        except tk.TclError as exc:
            message = str(exc).lower()
            if "no display name" in message or "connect to display" in message:
                self.skipTest(f"Tk display unavailable: {exc}")
            raise
        self.app.withdraw()
        self.addCleanup(self.app.destroy)
        self.pump_events()

    def pump_events(self):
        self.app.update_idletasks()
        self.app.update()

    def register_with_button(self, code="NOTE01", name="手帳小"):
        self.app.new_product()
        self.pump_events()
        self.app.code_var.set(code)
        self.app.name_var.set(name)
        self.app.case_size_var.set("6")
        self.app.reorder_point_var.set("5")
        self.app.save_button.invoke()
        self.pump_events()

    def receive_with_button(self, cases, units):
        self.app.receive_cases_var.set(cases)
        self.app.receive_units_var.set(units)
        self.app.receive_button.invoke()
        self.pump_events()

    def ship_with_button(self, units):
        self.app.ship_quantity_var.set(units)
        self.app.ship_button.invoke()
        self.pump_events()

    def displayed_rows(self):
        return tuple(
            (code, tuple(str(value) for value in self.app.tree.item(code, "values")),
             tuple(self.app.tree.item(code, "tags")))
            for code in self.app.tree.get_children()
        )

    def assert_row_stock(self, expected):
        self.assertEqual(self.app.tree.set("NOTE01", "stock"), str(expected))
        self.assertEqual(self.store.get_product("NOTE01").stock, expected)

    def assert_invalid_action_keeps_data_and_rows(self, action):
        products = self.store.list_products()
        rows = self.displayed_rows()
        previous_errors = self.showerror.call_count
        action()
        self.pump_events()
        self.assertEqual(self.showerror.call_count, previous_errors + 1)
        self.assertEqual(self.store.list_products(), products)
        self.assertEqual(self.displayed_rows(), rows)

    def test_register_button_adds_zero_stock_row_and_locks_code(self):
        self.register_with_button()
        self.assertEqual(self.app.tree.get_children(), ("NOTE01",))
        self.assertEqual(self.app.tree.set("NOTE01", "name"), "手帳小")
        self.assertEqual(self.app.tree.set("NOTE01", "case_size"), "6")
        self.assertEqual(self.app.tree.set("NOTE01", "reorder_point"), "5")
        self.assert_row_stock(0)
        self.assertEqual(str(self.app.code_entry.cget("state")), "readonly")
        self.app.code_entry.insert(0, "CHANGED")
        self.assertEqual(self.app.code_var.get(), "NOTE01")
        self.showerror.assert_not_called()

    def test_movement_buttons_update_stock_and_reorder_highlight(self):
        self.register_with_button()
        self.receive_with_button("1", "2")
        self.assert_row_stock(8)
        self.assertEqual(self.app.receive_cases_var.get(), "")
        self.assertEqual(self.app.receive_units_var.get(), "")
        self.ship_with_button("3")
        self.assert_row_stock(5)
        self.assertIn("low_stock", self.app.tree.item("NOTE01", "tags"))
        self.assertEqual(self.app.tree.set("NOTE01", "state"), "要発注")
        self.assertEqual(self.app.ship_quantity_var.get(), "")
        self.receive_with_button("", "1")
        self.assert_row_stock(6)
        self.assertNotIn("low_stock", self.app.tree.item("NOTE01", "tags"))
        self.assertEqual(self.app.tree.set("NOTE01", "state"), "")
        self.showerror.assert_not_called()

    def test_edit_button_changes_details_and_preserves_stock(self):
        self.register_with_button()
        self.receive_with_button("1", "2")
        self.app.name_var.set("手帳大")
        self.app.case_size_var.set("12")
        self.app.reorder_point_var.set("9")
        self.app.save_button.invoke()
        self.pump_events()
        self.assert_row_stock(8)
        self.assertEqual(self.app.tree.set("NOTE01", "name"), "手帳大")
        self.assertEqual(self.app.tree.set("NOTE01", "case_size"), "12")
        self.assertEqual(self.app.tree.set("NOTE01", "reorder_point"), "9")
        self.assertEqual(self.store.get_product("NOTE01").case_size, 12)
        self.showerror.assert_not_called()

    def test_search_code_name_no_hits_and_clear(self):
        self.register_with_button()
        self.register_with_button("CLIP02", "紙テープ")
        for query, expected in (
            ("TE0", ("NOTE01",)),
            ("帳", ("NOTE01",)),
            ("テープ", ("CLIP02",)),
            ("該当なし", ()),
        ):
            with self.subTest(query=query):
                self.app.search_var.set(query)
                self.pump_events()
                self.assertEqual(self.app.tree.get_children(), expected)
        self.app.search_var.set("")
        self.pump_events()
        self.assertCountEqual(self.app.tree.get_children(), ("NOTE01", "CLIP02"))
        self.showerror.assert_not_called()

    def test_invalid_save_shows_error_without_changing_data_or_rows(self):
        self.register_with_button()
        self.app.name_var.set("")
        self.assert_invalid_action_keeps_data_and_rows(self.app.save_button.invoke)
        self.app.new_product()
        self.pump_events()
        self.app.code_var.set("NOTE01")
        self.app.name_var.set("重複商品")
        self.app.case_size_var.set("6")
        self.app.reorder_point_var.set("5")
        self.assert_invalid_action_keeps_data_and_rows(self.app.save_button.invoke)

    def test_invalid_movement_shows_error_without_changing_data_or_rows(self):
        self.register_with_button()
        self.receive_with_button("1", "2")
        for cases, units in (("0", "0"), ("-1", "0"), ("0", "1.5")):
            with self.subTest(cases=cases, units=units):
                self.app.receive_cases_var.set(cases)
                self.app.receive_units_var.set(units)
                self.assert_invalid_action_keeps_data_and_rows(self.app.receive_button.invoke)
        for units in ("0", "-1", "1.5", "9"):
            with self.subTest(ship_quantity=units):
                self.app.ship_quantity_var.set(units)
                self.assert_invalid_action_keeps_data_and_rows(self.app.ship_button.invoke)

    def test_selection_and_new_form_control_movement_buttons(self):
        self.register_with_button()
        self.app.new_product()
        self.pump_events()
        self.assertEqual(str(self.app.code_entry.cget("state")), "normal")
        self.assertEqual(self.app.code_var.get(), "")
        self.assertTrue(self.app.receive_button.instate(["disabled"]))
        self.assertTrue(self.app.ship_button.instate(["disabled"]))
        self.app.tree.selection_set("NOTE01")
        self.pump_events()
        self.assertEqual(self.app.code_var.get(), "NOTE01")
        self.assertEqual(str(self.app.code_entry.cget("state")), "readonly")
        self.assertFalse(self.app.receive_button.instate(["disabled"]))
        self.assertFalse(self.app.ship_button.instate(["disabled"]))
        self.app.receive_cases_var.set("2")
        self.app.new_product()
        self.pump_events()
        self.assertEqual(self.app.receive_cases_var.get(), "")
        self.assertEqual(self.app.tree.selection(), ())
        self.showerror.assert_not_called()


if __name__ == "__main__":
    unittest.main()
