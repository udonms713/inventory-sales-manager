"""取消GUIの確認・競合・保存結果とEnterを、実Tkと明示的一時DBで検証する。"""

from pathlib import Path
import sqlite3
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from app import InventoryApp
from inventory import InventoryStore, MAX_INTEGER
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class CancellationGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-cancel-gui-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "explicit-cancellation.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("P", "確認用商品", 6, 2)
        self.store.receive("P", 0, 20)
        self.receipt_id = self.store.list_stock_history().items[0].id
        for name in ("askyesno", "showerror", "showinfo"):
            popup = patch(f"tkinter.messagebox.{name}")
            setattr(self, name, popup.start())
            self.addCleanup(popup.stop)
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
        self.window = self.app.open_history("stock")
        self.pump()

    def pump(self):
        self.app.update_idletasks()
        self.app.update()

    def select(self, history_id):
        self.window.tree.selection_set(str(history_id))
        self.pump()

    def shipment(self):
        self.store.ship("P", 3)
        history_id = self.store.list_stock_history().items[0].id
        self.window.search()
        self.select(history_id)
        return history_id

    def other_store(self):
        other = InventoryStore(self.database)
        self.addCleanup(other.close)
        return other

    def test_receipt_cancel_uses_id_and_updates_main_original_and_new_history(self):
        self.select(self.receipt_id)
        with patch.object(self.store, "cancel_receipt", wraps=self.store.cancel_receipt) as cancel:
            self.window.cancel_button.invoke()
            cancel.assert_called_once_with(self.receipt_id)
        self.assertEqual(self.store.get_product("P").stock, 0)
        self.assertEqual(self.app.tree.set("P", "stock"), "0")
        self.assertEqual(self.window.tree.set(str(self.receipt_id), "cancelled"), "取消済み")
        newest = self.store.list_stock_history().items[0]
        self.assertEqual(newest.kind, "reversal")
        self.assertFalse(self.window.tree.exists(str(newest.id)))
        self.assertEqual(newest.reversal_of_id, self.receipt_id)
        self.assertEqual(self.window.tree.selection(), ())
        self.showinfo.assert_called_once()

    def test_shipment_cancel_routes_only_to_shipment_api(self):
        history_id = self.shipment()
        with patch.object(self.store, "cancel_shipment", wraps=self.store.cancel_shipment) as cancel:
            self.window.cancel_button.invoke()
            cancel.assert_called_once_with(history_id)
        self.assertEqual(self.store.get_product("P").stock, 20)
        newest = self.store.list_stock_history().items[0]
        self.assertEqual(newest.kind, "reversal")
        self.assertFalse(self.window.tree.exists(str(newest.id)))
        self.assertEqual(self.window.tree.set(str(history_id), "cancelled"), "取消済み")
        self.showinfo.assert_called_once()

    def test_confirmation_describes_receipt_and_is_default_no(self):
        self.askyesno.return_value = False
        self.select(self.receipt_id)
        self.window.cancel_button.invoke()
        args, kwargs = self.askyesno.call_args
        self.assertEqual(args[0], "入荷取消")
        for text in ("確認用商品", f"履歴ID：{self.receipt_id}", "取消する数量：20個",
                     "現在庫（参考）：20個", "取消後の予定在庫（参考）：0個", "20個減ります"):
            self.assertIn(text, args[1])
        self.assertEqual(kwargs, {"parent": self.window, "default": "no"})

    def test_shipment_confirmation_describes_stock_increase(self):
        self.shipment()
        self.askyesno.return_value = False
        self.window.cancel_button.invoke()
        title, message = self.askyesno.call_args.args
        self.assertEqual(title, "出荷取消")
        self.assertIn("取消する数量：3個", message)
        self.assertIn("取消後の予定在庫（参考）：20個", message)
        self.assertIn("3個増えます", message)

    def test_no_escape_close_and_cancel_leave_database_unchanged(self):
        self.select(self.receipt_id)
        before = self.database.read_bytes()
        for response in (False, None):
            with self.subTest(response=response):
                self.askyesno.return_value = response
                self.window.cancel_button.invoke()
                self.assertEqual(self.database.read_bytes(), before)
                self.assertFalse(self.window.cancel_button.instate(["disabled"]))
        self.showinfo.assert_not_called()

    def test_history_selection_is_single_and_empty_selection_disables_cancel(self):
        self.assertEqual(str(self.window.tree.cget("selectmode")), "browse")
        self.assertTrue(self.window.cancel_button.instate(["disabled"]))
        self.assertIn("1件選択", self.window.cancel_status_var.get())

    def test_opening_adjustment_reversal_and_cancelled_are_disabled_with_reason(self):
        product = self.store.get_product("P")
        with self.store._history_write():
            self.store._record_movement(product, "opening", 0)
        opening_id = self.store.list_stock_history().items[0].id
        self.store.adjust_stock("P", 1, "OTHER")
        adjustment_id = self.store.list_stock_history().items[0].id
        self.store.cancel_receipt(self.receipt_id)
        reversal_id = self.store.list_stock_history().items[0].id
        self.window.search()
        self.assertFalse(self.window.tree.exists(str(reversal_id)))
        self.assertEqual(self.store.check_cancellation(reversal_id).reason_code, "REVERSAL")
        for history_id, reason in ((opening_id, "初期在庫"), (adjustment_id, "対象外"),
                                   (self.receipt_id, "取消済み")):
            with self.subTest(history_id=history_id):
                self.select(history_id)
                self.assertTrue(self.window.cancel_button.instate(["disabled"]))
                self.assertIn(reason, self.window.cancel_status_var.get())
                self.window.cancel_button.invoke()
        self.askyesno.assert_not_called()

    def test_insufficient_stock_disables_receipt_cancellation_and_explains(self):
        self.store.ship("P", 1)
        self.select(self.receipt_id)
        self.assertTrue(self.window.cancel_button.instate(["disabled"]))
        self.assertIn("現在庫が不足", self.window.cancel_status_var.get())

    def test_integer_overflow_disables_shipment_cancellation(self):
        self.store.receive("P", 0, MAX_INTEGER - 20)
        self.store.ship("P", 1)
        shipment_id = self.store.list_stock_history().items[0].id
        self.store.receive("P", 0, 1)
        self.window.search()
        self.select(shipment_id)
        self.assertTrue(self.window.cancel_button.instate(["disabled"]))
        self.assertIn("整数上限", self.window.cancel_status_var.get())

    def test_check_api_is_used_and_detail_balance_is_not_loaded_on_selection(self):
        with patch.object(self.store, "check_cancellation", wraps=self.store.check_cancellation) as check:
            with patch.object(self.window.reader, "get_stock_history") as detail:
                self.select(self.receipt_id)
                check.assert_called_with(self.receipt_id)
                detail.assert_not_called()

    def test_another_connection_cancelling_during_confirmation_is_rejected(self):
        other = self.other_store()
        self.select(self.receipt_id)

        def cancel_elsewhere(*_args, **_kwargs):
            other.cancel_receipt(self.receipt_id)
            return True

        self.askyesno.side_effect = cancel_elsewhere
        self.window.cancel_button.invoke()
        self.assertEqual(self.store.get_product("P").stock, 0)
        self.assertEqual(len(self.store.list_stock_history(kind="reversal").items), 1)
        self.showinfo.assert_not_called()
        self.assertIn("取消済み", self.showerror.call_args.args[1])

    def test_stock_shipped_during_confirmation_rejects_without_extra_history(self):
        other = self.other_store()
        self.select(self.receipt_id)

        def ship_elsewhere(*_args, **_kwargs):
            other.ship("P", 1)
            return True

        self.askyesno.side_effect = ship_elsewhere
        self.window.cancel_button.invoke()
        self.assertEqual(self.store.get_product("P").stock, 19)
        self.assertEqual(self.store.list_stock_history(kind="reversal").items, ())
        self.showinfo.assert_not_called()
        self.assertIn("現在庫が不足", self.showerror.call_args.args[1])

    def test_double_invocation_while_confirming_only_opens_one_dialog(self):
        self.select(self.receipt_id)

        def invoke_again(*_args, **_kwargs):
            self.assertTrue(self.window.cancel_button.instate(["disabled"]))
            self.window.cancel_selected()
            self.window.cancel_button.invoke()
            return True

        self.askyesno.side_effect = invoke_again
        with patch.object(self.store, "cancel_receipt", wraps=self.store.cancel_receipt) as cancel:
            self.window.cancel_button.invoke()
            cancel.assert_called_once()
        self.askyesno.assert_called_once()

    def test_double_invocation_during_write_and_success_cannot_resubmit(self):
        self.select(self.receipt_id)
        original = self.store.cancel_receipt

        def save(history_id):
            self.window.cancel_selected()
            return original(history_id)

        def close_success(*_args, **_kwargs):
            self.window.cancel_selected()
            self.window.cancel_button.invoke()

        self.showinfo.side_effect = close_success
        with patch.object(self.store, "cancel_receipt", side_effect=save) as cancel:
            self.window.cancel_button.invoke()
            self.window.cancel_selected()
            cancel.assert_called_once()

    def test_refresh_failure_keeps_committed_history_blocked_without_success(self):
        self.select(self.receipt_id)
        with patch.object(self.window.pager, "_loader", side_effect=sqlite3.OperationalError("private failure")):
            self.window.cancel_button.invoke()
        self.assertEqual(self.store.get_product("P").stock, 0)
        self.showinfo.assert_not_called()
        self.assertIn("保存は完了しましたが、画面更新に失敗しました", self.showerror.call_args.args[1])
        self.select(self.receipt_id)
        self.assertTrue(self.window.cancel_button.instate(["disabled"]))
        self.window.cancel_selected()
        self.assertEqual(len(self.store.list_stock_history(kind="reversal").items), 1)

    def test_database_write_error_never_shows_success_or_sqlite_details(self):
        self.select(self.receipt_id)
        with patch.object(self.store, "cancel_receipt", side_effect=sqlite3.OperationalError("private sqlite detail")):
            self.window.cancel_button.invoke()
        self.showinfo.assert_not_called()
        self.assertNotIn("private sqlite detail", self.showerror.call_args.args[1])
        self.assertIn("確認", self.showerror.call_args.args[1])
        self.assertEqual(self.store.get_product("P").stock, 20)

    def test_unknown_result_after_commit_is_blocked_until_state_is_checked(self):
        self.select(self.receipt_id)
        cancel = self.store.cancel_receipt

        def uncertain(history_id):
            cancel(history_id)
            raise sqlite3.OperationalError("lost acknowledgement")

        with patch.object(self.store, "cancel_receipt", side_effect=uncertain) as save:
            self.window.cancel_button.invoke()
            self.select(self.receipt_id)
            self.window.cancel_selected()
            save.assert_called_once()
        self.showinfo.assert_not_called()
        self.assertEqual(self.store.get_product("P").stock, 0)

    def test_database_busy_is_clear_and_retry_button_recovers(self):
        self.select(self.receipt_id)
        with patch.object(self.store, "cancel_receipt", side_effect=schema.DatabaseBusyError(schema.DB_BUSY_MESSAGE)):
            self.window.cancel_button.invoke()
        self.assertIn("DBが使用中です", self.showerror.call_args.args[1])
        self.assertFalse(self.window.cancel_button.instate(["disabled"]))
        self.showinfo.assert_not_called()

    def test_cancellation_commit_is_visible_to_separate_readonly_reader_and_balances(self):
        reader = self.store.open_history_reader()
        self.addCleanup(reader.close)
        self.select(self.receipt_id)
        self.window.cancel_button.invoke()
        movements = reader.list_stock_history(product_code="P").items
        self.assertEqual(movements[0].kind, "reversal")
        self.assertEqual(sum(item.quantity_delta for item in movements), self.store.get_product("P").stock)

    def test_refresh_keeps_filters_returns_first_page_and_closes_old_detail(self):
        for _ in range(55):
            self.store.receive("P", 0, 1)
        self.window.code_var.set("P")
        self.window.kind_var.set("入荷")
        self.window.search()
        self.window.next_page()
        self.select(self.receipt_id)
        self.window.open_detail()
        detail = self.window.detail_window
        self.window.cancel_button.invoke()
        self.assertEqual(self.window.pager.page_number, 1)
        self.assertEqual(self.window.code_var.get(), "P")
        self.assertEqual(self.window.kind_var.get(), "入荷")
        self.assertFalse(detail.winfo_exists())

    def test_enter_on_cancel_button_searches_only_and_never_reaches_global_binding(self):
        self.app.deiconify()
        self.select(self.receipt_id)
        self.window.cancel_button.focus_force()
        self.pump()
        escaped = []
        self.app.bind_all("<Return>", lambda _event: escaped.append(True))
        try:
            self.window.cancel_button.event_generate("<Return>")
            self.window.cancel_button.event_generate("<KeyRelease-Return>")
            self.pump()
        finally:
            self.app.unbind_all("<Return>")
        self.askyesno.assert_not_called()
        self.assertEqual(escaped, [])
        self.assertEqual(self.store.get_product("P").stock, 20)

    def test_background_main_actions_are_suppressed_while_dialog_is_open(self):
        self.select(self.receipt_id)

        def attempt_background_actions(*_args, **_kwargs):
            self.app.receive_cases_var.set("1")
            self.app.ship_quantity_var.set("1")
            self.app.name_var.set("変更を防ぐ")
            self.app.save_product()
            self.app.receive_stock()
            self.app.ship_stock()
            self.assertEqual(self.store.get_product("P").name, "確認用商品")
            self.assertEqual(self.store.get_product("P").stock, 20)
            return False

        self.askyesno.side_effect = attempt_background_actions
        self.window.cancel_button.invoke()
        self.showinfo.assert_not_called()


if __name__ == "__main__":
    unittest.main()
