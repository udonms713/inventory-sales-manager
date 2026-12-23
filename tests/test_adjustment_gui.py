"""在庫調整の実Tkウィジェットと一時DBによる保存・競合・Enter検証。"""

from pathlib import Path
import sqlite3
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from app import InventoryApp
from inventory import InventoryStore, MAX_INTEGER, ValidationError
import schema
from stock_gui import MAX_ADJUSTMENT_QUANTITY, parse_adjustment_quantity


WORKSPACE = Path(__file__).resolve().parents[1]


class AdjustmentQuantityTests(unittest.TestCase):
    def test_signed_ascii_quantities_and_bounds(self):
        self.assertEqual(MAX_ADJUSTMENT_QUANTITY, 10_000)
        for value, expected in (("1", 1), ("+3", 3), ("-3", -3),
                                ("10000", 10000), ("-10000", -10000)):
            with self.subTest(value=value):
                self.assertEqual(parse_adjustment_quantity(value), expected)

    def test_long_leading_zeros_do_not_hit_python_integer_limit(self):
        self.assertEqual(parse_adjustment_quantity("+" + "0" * 5000 + "2"), 2)
        self.assertEqual(parse_adjustment_quantity("-" + "0" * 5000 + "2"), -2)

    def test_zero_is_rejected_even_with_sign_or_leading_zeros(self):
        for value in ("0", "+0", "-0", "000"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                parse_adjustment_quantity(value)

    def test_only_ascii_digits_and_one_leading_sign_are_allowed(self):
        for value in ("", "１", "-３", "1.0", "1e2", "++1", "1-", " 1", "1 ", "1\n"):
            with self.subTest(value=value), self.assertRaises(ValidationError) as error:
                parse_adjustment_quantity(value)
            self.assertIn("半角数字", str(error.exception))

    def test_adjustment_limit_rejects_both_signs_and_giant_input(self):
        for value in ("10001", "+10001", "-10001", "9" * 5000):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                parse_adjustment_quantity(value)


class AdjustmentGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-adjustment-gui-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "explicit-adjustment.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("P", "確認用テープ", 6, 2)
        self.store.receive("P", 0, 20)
        for name in ("showerror", "showinfo", "showwarning", "askyesno"):
            popup_patch = patch(f"stock_gui.messagebox.{name}")
            setattr(self, name, popup_patch.start())
            self.addCleanup(popup_patch.stop)
        self.askyesno.return_value = True
        try:
            self.app = InventoryApp(self.store)
        except tk.TclError as exc:
            if "no display name" in str(exc).lower() or "connect to display" in str(exc).lower():
                self.skipTest(f"Tk display unavailable: {exc}")
            raise
        self.addCleanup(self.app.destroy)
        self.app.withdraw()
        self.app.refresh_products(preferred_code="P")
        self.pump()

    def pump(self):
        self.app.update_idletasks()
        self.app.update()

    def open_window(self, quantity="3", reason="棚卸差異"):
        window = self.app.open_adjustment()
        self.pump()
        window.quantity_var.set(quantity)
        window.reason_var.set(reason)
        return window

    def invoke(self, window):
        window.save_button.invoke()
        self.pump()

    def state(self):
        return (self.store.get_product("P"), self.store.list_stock_history().items)

    def other_store(self):
        other = InventoryStore(self.database)
        self.addCleanup(other.close)
        return other

    def popup_text(self, mock):
        return " ".join(str(part) for call in mock.call_args_list for part in call.args)

    def enter_events(self):
        keypad = (("<Return>", {"state": 0x20000}),
                  ("<KeyRelease-Return>", {"state": 0x20000})) if (
                      self.app.tk.call("tk", "windowingsystem") == "win32") else (
                          ("<KP_Enter>", {}), ("<KeyRelease-KP_Enter>", {}))
        return (("<Return>", {}), ("<KeyRelease-Return>", {}), *keypad)

    def test_selected_product_display_and_single_window_reuse(self):
        window = self.open_window()
        self.assertEqual(window.code, "P")
        self.assertIn("P", window.product_var.get())
        self.assertIn("確認用テープ", window.product_var.get())
        self.assertIn("20", window.stock_var.get())
        self.assertIn("23", window.preview_var.get())
        self.assertIs(self.app.open_adjustment(), window)
        self.store.add_product("Q", "別の商品", 1, 0)
        self.app.refresh_products(preferred_code="Q")
        replacement = self.app.open_adjustment()
        self.assertEqual(replacement.code, "Q")
        self.assertIsNot(replacement, window)

    def test_no_selected_product_cannot_open_adjustment(self):
        self.app.new_product()
        self.assertTrue(self.app.adjust_button.instate(["disabled"]))
        self.assertIsNone(self.app.open_adjustment())

    def test_confirmation_defaults_no_and_contains_saved_inputs(self):
        window = self.open_window("-3", "破損")
        self.askyesno.return_value = False
        before = self.state()
        self.invoke(window)
        self.askyesno.assert_called_once()
        self.assertEqual(self.askyesno.call_args.kwargs["default"], "no")
        self.assertIs(self.askyesno.call_args.kwargs["parent"], window)
        text = self.popup_text(self.askyesno)
        for expected in ("確認用テープ", "20", "-3", "17", "破損"):
            self.assertIn(expected, text)
        self.assertEqual(self.state(), before)
        self.showinfo.assert_not_called()

    def test_cancel_results_never_write_and_controls_recover(self):
        window = self.open_window()
        for answer in (False, None):
            with self.subTest(answer=answer):
                before = self.state()
                self.askyesno.return_value = answer
                self.invoke(window)
                self.assertEqual(self.state(), before)
                self.assertFalse(window.save_button.instate(["disabled"]))
                self.assertFalse(self.app.ship_button.instate(["disabled"]))
        self.showinfo.assert_not_called()

    def test_positive_and_negative_adjustments_update_main_and_readonly_history(self):
        window = self.open_window("+3", "棚卸差異")
        history = self.app.open_history("stock")
        history.code_var.set("P")
        history.search()
        reader = self.store.open_history_reader()
        self.addCleanup(reader.close)
        for quantity, reason, expected in (("+3", "棚卸差異", 23), ("-2", "廃棄", 21)):
            with self.subTest(quantity=quantity):
                window.quantity_var.set(quantity)
                window.reason_var.set(reason)
                self.invoke(window)
                self.assertEqual(self.store.get_product("P").stock, expected)
                self.assertEqual(self.app.tree.set("P", "stock"), str(expected))
                movement = reader.list_stock_history(product_code="P").items[0]
                self.assertEqual(movement.kind, "adjustment")
                self.assertEqual(movement.quantity_delta, int(quantity))
                self.assertIn(str(movement.id), history.tree.get_children())
                self.assertEqual(history.code_var.get(), "P")
                self.assertEqual(history.pager.page_number, 1)
                self.assertEqual(window.quantity_var.get(), "")
                self.assertEqual(window.reason_var.get(), "")
        self.assertEqual(self.showinfo.call_count, 2)
        self.showerror.assert_not_called()
        self.assertEqual(sum(row.quantity_delta for row in reader.list_stock_history().items), 21)

    def test_invalid_quantities_and_reasons_never_confirm_or_save(self):
        window = self.open_window()
        invalid = [(quantity, "棚卸差異") for quantity in
                   ("0", "１", "1.5", "", "10001", "-10001", "--2")]
        invalid.extend((("1", ""), ("1", "INVALID"), ("1", "DAMAGE")))
        for quantity, reason in invalid:
            with self.subTest(quantity=quantity, reason=reason):
                before = self.state()
                window.quantity_var.set(quantity)
                window.reason_var.set(reason)
                previous = self.showerror.call_count
                window.save_adjustment()
                self.pump()
                self.assertEqual(self.state(), before)
                self.assertEqual(self.showerror.call_count, previous + 1)
        self.askyesno.assert_not_called()
        self.showinfo.assert_not_called()

    def test_adjustment_below_zero_is_rejected_without_history(self):
        window = self.open_window("-21")
        before = self.state()
        self.invoke(window)
        self.assertEqual(self.state(), before)
        self.askyesno.assert_not_called()
        self.showerror.assert_called_once()
        self.showinfo.assert_not_called()

    def test_adjustment_above_sqlite_integer_limit_is_rejected(self):
        self.store.receive("P", 0, MAX_INTEGER - 20)
        self.app.refresh_products(preferred_code="P")
        window = self.open_window("1")
        before = self.state()
        self.invoke(window)
        self.assertEqual(self.state(), before)
        self.askyesno.assert_not_called()
        self.showerror.assert_called_once()
        self.showinfo.assert_not_called()

    def test_confirmation_fetches_latest_stock_even_when_display_is_stale(self):
        window = self.open_window("-3")
        other = self.other_store()
        other.ship("P", 2)
        with patch.object(self.store, "adjust_stock", wraps=self.store.adjust_stock) as saving:
            self.invoke(window)
        self.assertEqual(saving.call_args.kwargs["expected_stock"], 18)
        text = self.popup_text(self.askyesno)
        self.assertIn("18", text)
        self.assertIn("15", text)
        self.assertEqual(self.store.get_product("P").stock, 15)

    def test_other_connection_change_after_confirmation_rejects_adjustment_and_reloads(self):
        window = self.open_window("-3")
        other = self.other_store()
        after_external = []

        def confirm(*_args, **_kwargs):
            other.ship("P", 2)
            after_external.append(self.state())
            return True

        self.askyesno.side_effect = confirm
        self.invoke(window)
        self.assertEqual(self.state(), after_external[0])
        self.assertEqual(window.product.stock, 18)
        self.assertIn("18", window.stock_var.get())
        self.assertIn("在庫が変更されました。最新の在庫を確認してください", self.popup_text(self.showerror))
        self.assertFalse(window.save_button.instate(["disabled"]))
        self.showinfo.assert_not_called()

    def test_success_message_uses_committed_result_despite_later_stock_change(self):
        window = self.open_window("3", "その他")
        window.reason_text_var.set("在庫確認")
        other = self.other_store()
        original_refresh = self.app.refresh_products
        changed = False

        def change_before_refresh(*args, **kwargs):
            nonlocal changed
            if not changed:
                changed = True
                self.assertFalse(self.store._connection.in_transaction)
                other.receive("P", 0, 5)
            return original_refresh(*args, **kwargs)

        with patch.object(self.app, "refresh_products", side_effect=change_before_refresh):
            self.invoke(window)
        self.assertEqual(self.store.get_product("P").stock, 28)
        self.assertEqual(self.app.tree.set("P", "stock"), "28")
        text = self.popup_text(self.showinfo)
        for expected in ("確認用テープ", "3", "23", "その他"):
            self.assertIn(expected, text)
        self.assertNotIn("28", text)

    def test_refresh_failure_after_commit_clears_inputs_and_cannot_resubmit(self):
        window = self.open_window()
        with patch.object(self.store, "list_products", side_effect=sqlite3.OperationalError("private read error")):
            self.invoke(window)
        self.assertEqual(self.store.get_product("P").stock, 23)
        self.assertEqual(window.quantity_var.get(), "")
        self.assertIn("保存は完了しましたが、画面更新に失敗しました", self.popup_text(self.showerror) + self.popup_text(self.showwarning))
        before = self.state()
        self.invoke(window)
        self.assertEqual(self.state(), before)

    def test_history_refresh_failure_reports_saved_state_and_prevents_repeat(self):
        window = self.open_window()
        history = self.app.open_history("stock")
        with patch.object(history.pager, "_loader", side_effect=sqlite3.OperationalError("private history error")):
            self.invoke(window)
        self.assertEqual(self.store.get_product("P").stock, 23)
        self.assertEqual(self.app.tree.set("P", "stock"), "23")
        self.assertIn("保存は完了しましたが、画面更新に失敗しました", self.popup_text(self.showerror) + self.popup_text(self.showwarning))
        self.assertEqual(window.quantity_var.get(), "")

    def test_write_failure_hides_internal_error_and_requires_state_recheck(self):
        window = self.open_window()
        before = self.state()
        with patch.object(self.store, "adjust_stock", side_effect=sqlite3.OperationalError("private sqlite detail")):
            self.invoke(window)
        self.assertEqual(self.state(), before)
        text = self.popup_text(self.showerror)
        self.assertNotIn("private sqlite detail", text)
        self.assertIn("確認", text)
        self.showinfo.assert_not_called()
        self.assertTrue(window.save_button.instate(["disabled"]))
        with patch.object(self.store, "adjust_stock", wraps=self.store.adjust_stock) as saving:
            window.save_adjustment()
            saving.assert_not_called()
        window.refresh_button.invoke()
        self.pump()
        self.assertEqual(window.quantity_var.get(), "")
        self.assertFalse(window.save_button.instate(["disabled"]))

    def test_real_write_lock_is_japanese_and_controls_recover(self):
        window = self.open_window()
        self.store._connection.execute("PRAGMA busy_timeout = 20")
        lock = sqlite3.connect(self.database)
        self.addCleanup(lock.close)
        lock.execute("BEGIN IMMEDIATE")
        try:
            self.invoke(window)
        finally:
            lock.rollback()
        self.assertEqual(self.store.get_product("P").stock, 20)
        self.assertIn("DBが使用中", self.popup_text(self.showerror))
        self.assertFalse(window.save_button.instate(["disabled"]))
        self.showinfo.assert_not_called()

    def test_reentrant_confirmation_and_write_cannot_submit_twice_or_write_main(self):
        window = self.open_window()
        self.app.receive_cases_var.set("1")
        self.app.ship_quantity_var.set("1")

        def confirm(*_args, **_kwargs):
            self.assertTrue(window.save_button.instate(["disabled"]))
            window.save_adjustment()
            self.app.save_product()
            self.app.receive_stock()
            self.app.ship_stock()
            return True

        self.askyesno.side_effect = confirm
        with patch.object(self.store, "adjust_stock", wraps=self.store.adjust_stock) as saving:
            self.invoke(window)
            saving.assert_called_once()
        self.askyesno.assert_called_once()
        self.assertEqual(self.store.get_product("P").stock, 23)
        self.assertEqual(len(self.store.list_stock_history().items), 2)

    def test_reentrant_write_and_success_popup_cannot_submit_twice(self):
        window = self.open_window()
        original = self.store.adjust_stock

        def saving(*args, **kwargs):
            window.save_adjustment()
            window.save_button.invoke()
            return original(*args, **kwargs)

        self.showinfo.side_effect = lambda *_args, **_kwargs: window.save_adjustment()
        with patch.object(self.store, "adjust_stock", side_effect=saving) as save:
            self.invoke(window)
            save.assert_called_once()
        self.assertEqual(self.store.get_product("P").stock, 23)
        self.showinfo.assert_called_once()

    def test_adjustment_enter_is_consumed_before_global_or_main_bindings(self):
        self.app.deiconify()
        window = self.open_window()
        history = self.app.open_history("stock")
        escaped = []
        sequences = ("<Return>", "<KeyRelease-Return>", "<KP_Enter>", "<KeyRelease-KP_Enter>")
        for sequence in sequences:
            self.app.bind_all(sequence, lambda _event: escaped.append(True))
        try:
            before = self.state()
            for widget in (window.save_button, window.refresh_button):
                window.lift()
                widget.focus_force()
                self.pump()
                self.assertEqual(self.app.focus_get(), widget)
                for sequence, options in self.enter_events():
                    widget.event_generate(sequence, **options)
                    self.pump()
            self.assertEqual(self.state(), before)
            self.assertEqual(escaped, [])
            self.askyesno.assert_not_called()
            self.assertTrue(history.winfo_exists())
        finally:
            for sequence in sequences:
                self.app.unbind_all(sequence)

    def test_enter_after_success_cannot_repeat_adjustment_or_main_action(self):
        self.app.deiconify()
        window = self.open_window()
        self.invoke(window)
        before = self.state()
        for button in (window.save_button, self.app.save_button, self.app.receive_button, self.app.ship_button):
            button.focus_force()
            self.pump()
            for sequence, options in self.enter_events():
                button.event_generate(sequence, **options)
                self.pump()
        self.assertEqual(self.state(), before)
        self.showinfo.assert_called_once()
        self.askyesno.assert_called_once()

    def test_cancellation_from_another_window_is_blocked_during_adjustment(self):
        window = self.open_window()
        history = self.app.open_history("stock")
        history.tree.selection_set(history.tree.get_children()[0])
        self.pump()

        def confirm(*_args, **_kwargs):
            history.cancel_selected()
            return True

        self.askyesno.side_effect = confirm
        with patch.object(self.store, "cancel_receipt", wraps=self.store.cancel_receipt) as cancel:
            self.invoke(window)
            cancel.assert_not_called()
        self.askyesno.assert_called_once()
        self.assertEqual(self.store.get_product("P").stock, 23)

    def test_adjustment_from_another_window_is_blocked_during_cancellation(self):
        window = self.open_window()
        history = self.app.open_history("stock")
        history.tree.selection_set(history.tree.get_children()[0])
        self.pump()

        def confirm(*_args, **_kwargs):
            window.save_adjustment()
            return True

        self.askyesno.side_effect = confirm
        with patch.object(self.store, "adjust_stock", wraps=self.store.adjust_stock) as saving:
            history.cancel_button.invoke()
            self.pump()
            saving.assert_not_called()
        self.askyesno.assert_called_once()
        self.assertEqual(self.store.get_product("P").stock, 0)

    def test_lost_acknowledgement_after_commit_never_reports_success_or_resends(self):
        window = self.open_window()
        original = self.store.adjust_stock

        def uncertain(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("private acknowledgement failure")

        with patch.object(self.store, "adjust_stock", side_effect=uncertain) as saving:
            self.invoke(window)
            window.save_adjustment()
            saving.assert_called_once()
        self.assertEqual(self.store.get_product("P").stock, 23)
        self.showinfo.assert_not_called()
        self.assertTrue(window.save_button.instate(["disabled"]))
        self.assertNotIn("private", self.popup_text(self.showerror))
        self.assertIn("保存結果を確認できません", self.popup_text(self.showerror))

    def test_read_connection_errors_hide_sqlite_details_and_allow_reload(self):
        window = self.open_window()
        with patch.object(self.store, "get_product", side_effect=sqlite3.ProgrammingError("private connection")):
            window.reload_product()
        self.assertTrue(window.save_button.instate(["disabled"]))
        self.assertNotIn("private", self.popup_text(self.showerror))
        self.assertTrue(window.reload_product())
        self.assertFalse(window.save_button.instate(["disabled"]))

    def test_oserror_while_refreshing_reports_completed_save(self):
        window = self.open_window()
        with patch.object(self.store, "list_products", side_effect=OSError("private refresh failure")):
            self.invoke(window)
        self.assertEqual(self.store.get_product("P").stock, 23)
        self.assertEqual(window.quantity_var.get(), "")
        self.assertIn("保存は完了しましたが、画面更新に失敗しました", self.popup_text(self.showerror))
        self.showinfo.assert_not_called()


if __name__ == "__main__":
    unittest.main()
