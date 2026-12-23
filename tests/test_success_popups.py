"""Success notifications and keyboard regressions using only temporary data."""

from pathlib import Path
import sqlite3
import tempfile
import tkinter as tk
from tkinter import messagebox
import unittest
from unittest.mock import patch

from app import InventoryApp
from inventory import InventoryStore


WORKSPACE = Path(__file__).resolve().parents[1]
REFRESH_WARNING = "保存は完了しました。一覧の更新に失敗したため、再読み込みしてください"


class SuccessPopupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-popups-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "inventory.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        for name in ("showerror", "showinfo"):
            popup_patch = patch(f"app.messagebox.{name}")
            setattr(self, name, popup_patch.start())
            self.addCleanup(popup_patch.stop)
        try:
            self.app = InventoryApp(self.store)
        except tk.TclError as exc:
            if "no display name" in str(exc).lower() or "connect to display" in str(exc).lower():
                self.skipTest(f"Tk display unavailable: {exc}")
            raise
        self.app.withdraw()
        self.addCleanup(self.app.destroy)
        self.pump_events()

    def pump_events(self):
        self.app.update_idletasks()
        self.app.update()

    def select_product(self, code="POP001", stock=0):
        self.store.add_product(code, "確認用テープ", "6", "5")
        if stock:
            self.store.receive(code, "0", str(stock))
        self.app.refresh_products(preferred_code=code)
        self.pump_events()

    def prepare_action(self, action, code="POP001"):
        if action == "register":
            self.app.new_product()
            self.app.code_var.set(code)
            self.app.name_var.set("確認用テープ")
            self.app.case_size_var.set("6")
            self.app.reorder_point_var.set("5")
            return self.app.save_button, "add_product", 0
        self.select_product(code, stock=14)
        if action == "update":
            self.app.name_var.set("変更後テープ")
            return self.app.save_button, "update_product", 14
        if action == "receive":
            self.app.receive_cases_var.set("1")
            self.app.receive_units_var.set("2")
            return self.app.receive_button, "receive", 22
        self.app.ship_quantity_var.set("3")
        return self.app.ship_button, "ship", 11

    def invoke(self, button):
        button.invoke()
        self.pump_events()

    def assert_success(self, message):
        self.showinfo.assert_called_once_with(
            "在庫・入出荷・売上管理システム", message, parent=self.app, default=messagebox.OK
        )
        self.assertEqual(self.app.status_var.get(), message)
        self.showerror.assert_not_called()

    def test_registration_names_the_saved_product(self):
        button, _, _ = self.prepare_action("register")
        self.app.name_var.set("  確認用テープ  ")
        self.invoke(button)
        self.assert_success("商品『確認用テープ』を登録しました。")
        self.assertEqual(self.store.get_product("POP001").stock, 0)

    def test_update_names_the_updated_product(self):
        button, _, _ = self.prepare_action("update")
        self.invoke(button)
        self.assert_success("商品『変更後テープ』を更新しました。")
        self.assertEqual(self.store.get_product("POP001").name, "変更後テープ")

    def test_unchanged_update_is_successful(self):
        self.select_product(stock=14)
        before = self.store.get_product("POP001")
        self.invoke(self.app.save_button)
        self.assert_success("商品『確認用テープ』を更新しました。")
        self.assertEqual(self.store.get_product("POP001"), before)

    def test_receipt_shows_combined_units_and_resulting_stock(self):
        self.select_product(stock=6)
        self.app.receive_cases_var.set("1")
        self.app.receive_units_var.set("2")
        self.invoke(self.app.receive_button)
        self.assert_success("確認用テープを8個入荷しました。在庫：14個")
        self.assertEqual(self.store.get_product("POP001").stock, 14)

    def test_shipment_shows_units_and_resulting_stock(self):
        self.prepare_action("ship")
        self.invoke(self.app.ship_button)
        self.assert_success("確認用テープを3個出荷しました。在庫：11個")
        self.assertEqual(self.store.get_product("POP001").stock, 11)

    def test_receipt_accepts_blank_components_and_long_leading_zeros(self):
        for index, (cases, units, amount) in enumerate((
            ("", "2", 2),
            ("1", " ", 6),
            ("0" * 5000 + "1", "0" * 5000 + "2", 8),
        )):
            with self.subTest(index=index):
                self.select_product(f"Q{index}")
                self.showinfo.reset_mock()
                self.app.receive_cases_var.set(cases)
                self.app.receive_units_var.set(units)
                self.invoke(self.app.receive_button)
                self.assert_success(f"確認用テープを{amount}個入荷しました。在庫：{amount}個")

    def test_shipment_accepts_long_leading_zeros(self):
        self.select_product(stock=14)
        self.app.ship_quantity_var.set("0" * 5000 + "3")
        self.invoke(self.app.ship_button)
        self.assert_success("確認用テープを3個出荷しました。在庫：11個")

    def test_receipt_uses_persisted_case_size_despite_unsaved_edit(self):
        self.select_product()
        self.app.case_size_var.set("12")
        self.app.receive_cases_var.set("1")
        self.app.receive_units_var.set("2")
        self.invoke(self.app.receive_button)
        self.assert_success("確認用テープを8個入荷しました。在庫：8個")

    def test_receipt_amount_does_not_include_concurrent_stock_change(self):
        self.select_product(stock=6)
        other = InventoryStore(self.database)
        self.addCleanup(other.close)
        other.receive("POP001", "0", "10")
        self.app.receive_cases_var.set("1")
        self.app.receive_units_var.set("2")
        self.invoke(self.app.receive_button)
        self.assert_success("確認用テープを8個入荷しました。在庫：24個")

    def test_movement_message_retains_committed_result_when_refresh_sees_later_change(self):
        other = InventoryStore(self.database)
        self.addCleanup(other.close)
        for action in ("receive", "ship"):
            with self.subTest(action=action):
                code = f"L{action[:3]}"
                button, _, expected_stock = self.prepare_action(action, code)
                self.showinfo.reset_mock()
                original_listing = self.store.list_products

                def change_after_commit(search):
                    self.assertFalse(self.store._connection.in_transaction)
                    self.assertEqual(other.get_product(code).stock, expected_stock)
                    other.receive(code, "0", "5")
                    return original_listing(search)

                with patch.object(self.store, "list_products", side_effect=change_after_commit):
                    self.invoke(button)
                verb, amount = ("入荷", 8) if action == "receive" else ("出荷", 3)
                self.assert_success(
                    f"確認用テープを{amount}個{verb}しました。在庫：{expected_stock}個"
                )
                self.assertEqual(self.app.tree.set(code, "stock"), str(expected_stock + 5))

    def test_database_write_failure_never_shows_success_for_any_action(self):
        connection = sqlite3.connect(self.database)
        self.addCleanup(connection.close)
        for action in ("register", "update", "receive", "ship"):
            with self.subTest(action=action):
                code = f"F{action[:3]}"
                button, _, _ = self.prepare_action(action, code)
                before = self.store.list_products()
                operation = "INSERT" if action == "register" else "UPDATE"
                with connection:
                    connection.execute(f"""
                        CREATE TRIGGER reject_{action} BEFORE {operation} ON products
                        WHEN NEW.code = '{code}'
                        BEGIN SELECT RAISE(ABORT, 'injected save failure'); END
                    """)
                self.showinfo.reset_mock()
                self.showerror.reset_mock()
                with patch.object(self.store, "list_products", wraps=self.store.list_products) as listing:
                    self.invoke(button)
                    listing.assert_not_called()
                self.showinfo.assert_not_called()
                self.showerror.assert_called_once()
                self.assertEqual(self.store.list_products(), before)

    def test_refresh_failure_after_commit_never_shows_success_for_any_action(self):
        for action in ("register", "update", "receive", "ship"):
            with self.subTest(action=action):
                code = f"R{action[:3]}"
                button, _, expected_stock = self.prepare_action(action, code)
                self.showinfo.reset_mock()
                self.showerror.reset_mock()

                def fail_after_commit(_search):
                    self.assertFalse(self.store._connection.in_transaction)
                    self.assertEqual(self.store.get_product(code).stock, expected_stock)
                    raise sqlite3.OperationalError("injected list failure")

                with patch.object(self.store, "list_products", side_effect=fail_after_commit):
                    self.invoke(button)
                self.showinfo.assert_not_called()
                self.showerror.assert_called_once_with(
                    "入力・保存エラー", REFRESH_WARNING, parent=self.app
                )
                self.assertEqual(self.app.status_var.get(), REFRESH_WARNING)
                self.assertEqual(self.store.get_product(code).stock, expected_stock)
                if action == "update":
                    self.assertEqual(self.store.get_product(code).name, "変更後テープ")
                if action in ("receive", "ship"):
                    self.assertEqual(self.app.receive_cases_var.get(), "")
                    self.assertEqual(self.app.receive_units_var.get(), "")
                    self.assertEqual(self.app.ship_quantity_var.get(), "")

    def test_invalid_input_never_shows_success_for_any_action(self):
        for action in ("register", "update", "receive", "ship"):
            with self.subTest(action=action):
                button, _, _ = self.prepare_action(action, f"I{action[:3]}")
                if action in ("register", "update"):
                    self.app.name_var.set("")
                elif action == "receive":
                    self.app.receive_cases_var.set("0")
                    self.app.receive_units_var.set("0")
                else:
                    self.app.ship_quantity_var.set("15")
                before = self.store.list_products()
                self.showinfo.reset_mock()
                self.showerror.reset_mock()
                self.invoke(button)
                self.showinfo.assert_not_called()
                self.showerror.assert_called_once()
                self.assertEqual(self.store.list_products(), before)

    def test_edit_and_receipt_conflicts_never_show_success(self):
        other = InventoryStore(self.database)
        self.addCleanup(other.close)
        for action in ("update", "receive"):
            with self.subTest(action=action):
                code = f"C{action[:3]}"
                button, _, _ = self.prepare_action(action, code)
                other.update_product(code, "別画面で変更", "12", "5")
                before = other.list_products()
                self.showinfo.reset_mock()
                self.showerror.reset_mock()
                self.invoke(button)
                self.showinfo.assert_not_called()
                self.showerror.assert_called_once()
                self.assertEqual(self.store.list_products(), before)

    def test_enter_after_popup_cannot_repeat_any_background_action(self):
        self.app.deiconify()
        self.pump_events()
        sequences = ("<KeyPress-Return>", "<KeyRelease-Return>",
                     "<KeyPress-KP_Enter>", "<KeyRelease-KP_Enter>")
        for action in ("register", "update", "receive", "ship"):
            with self.subTest(action=action):
                code = f"E{action[:3]}"
                button, method, _ = self.prepare_action(action, code)
                self.showinfo.reset_mock()
                self.showerror.reset_mock()
                original_tags = button.bindtags()
                observer = f"EnterObserver_{action}"
                button.bindtags((original_tags[0], observer, *original_tags[1:]))
                dispatched = []

                def repeat_if_event_escapes(_event):
                    dispatched.append(True)
                    button.invoke()

                for sequence in sequences:
                    self.app.bind_class(observer, sequence, repeat_if_event_escapes)
                try:
                    with patch.object(self.store, method, wraps=getattr(self.store, method)) as saving:
                        self.invoke(button)
                        before = self.store.list_products()
                        button.focus_force()
                        self.pump_events()
                        self.assertEqual(self.app.focus_get(), button)
                        for sequence in sequences:
                            button.event_generate(sequence)
                            self.pump_events()
                        saving.assert_called_once()
                        self.assertEqual(self.store.list_products(), before)
                    self.assertEqual(dispatched, [])
                    self.showinfo.assert_called_once()
                    self.showerror.assert_not_called()
                finally:
                    button.bindtags(original_tags)
                    for sequence in sequences:
                        self.app.unbind_class(observer, sequence)

    def test_title_and_visible_heading_use_inventory_name(self):
        texts = [self.app.title()]

        def collect(widget):
            if "text" in widget.keys():
                texts.append(str(widget.cget("text")))
            for child in widget.winfo_children():
                collect(child)

        collect(self.app)
        self.assertEqual(self.app.title(), "在庫・入出荷・売上管理システム")
        # ウィンドウと本文の見出しが同じ正式名称を表示する。
        self.assertEqual(texts.count(self.app.title()), 2)
        self.app._show_success("表示確認")
        self.showinfo.assert_called_once_with(
            "在庫・入出荷・売上管理システム", "表示確認", parent=self.app, default=messagebox.OK)
        self.assertIn("在庫（個）", [self.app.tree.heading(c, "text") for c in self.app.tree["columns"]])


if __name__ == "__main__":
    unittest.main()
