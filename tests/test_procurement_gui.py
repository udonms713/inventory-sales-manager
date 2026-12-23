"""仕入先GUIを新規の使い捨てDBと実Tkinterで検証する。"""

from contextlib import closing
from pathlib import Path
import gc
import sqlite3
import tempfile
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app import InventoryApp
from inventory import InventoryStore, MAX_INTEGER
import procurement_gui
from receipts import ReceiptStore
import schema
from suppliers import Supplier, SupplierStore
from tests.test_windows_ime import FakeIme
from windows_ime import HalfWidthInput


WORKSPACE = Path(__file__).resolve().parents[1]


class ProcurementGuiTests(unittest.TestCase):
    def setUp(self):
        # 次の並列DB試験のワーカーでTk変数を遅延破棄させない。
        self.addCleanup(gc.collect)
        directory = tempfile.TemporaryDirectory(prefix=".test-procurement-gui-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "explicit-v2.sqlite3"
        schema.create_v2_database(self.database)
        popup = patch("procurement_gui.messagebox.showerror")
        self.showerror = popup.start()
        self.addCleanup(popup.stop)
        self.addCleanup(self.showerror.reset_mock, return_value=True, side_effect=True)
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            if "no display name" in str(exc).lower() or "connect to display" in str(exc).lower():
                self.skipTest(f"Tk display unavailable: {exc}")
            raise
        self.addCleanup(self.close_root)
        self.root.store = SimpleNamespace(db_path=self.database)
        self.root.begin_stock_operation = Mock(return_value=True)
        self.root.end_stock_operation = Mock()
        self.root.refresh_after_stock_change = Mock(return_value=True)
        self.root.withdraw()

    def close_root(self):
        if self.root is not None:
            self.root.destroy()
            self.root = None

    def pump(self):
        self.root.update_idletasks()
        self.root.update()

    def open_window(self, product_code=None):
        window = procurement_gui.open_procurement_window(self.root, self.database, product_code)
        self.assertIsNotNone(window)
        self.pump()
        return window

    def rows(self, window):
        return [window.tree.item(item, "values") for item in window.tree.get_children()]

    def error_text(self):
        return self.showerror.call_args.args[1]

    def test_initialization_shows_explicit_database_and_empty_list_without_writes(self):
        before = self.database.read_bytes()
        window = self.open_window()
        self.assertIsInstance(window, tk.Toplevel)
        self.assertIs(window.master, self.root)
        self.assertEqual(window.title(), "仕入・入荷")
        self.assertIn(str(self.database.resolve()), window.db_label.cget("text"))
        self.assertEqual(self.rows(window), [])
        self.assertEqual(self.database.read_bytes(), before)
        self.showerror.assert_not_called()

    def test_list_includes_active_and_inactive_suppliers_in_api_order(self):
        with closing(SupplierStore(self.database)) as store:
            inactive = store.add_supplier("Z無効")
            store.add_supplier("A有効")
            store.deactivate_supplier(inactive.id)
        window = self.open_window()
        self.assertEqual(self.rows(window), [("A有効", "有効"), ("Z無効", "無効")])

    def test_registration_delegates_raw_input_and_refreshes_committed_list(self):
        window = self.open_window()
        window.name_var.set("\u3000新規仕入先 \t")
        with patch.object(window.store, "add_supplier", wraps=window.store.add_supplier) as add, \
                patch.object(window.store, "list_suppliers", wraps=window.store.list_suppliers) as listing:
            window.save_button.invoke()
        add.assert_called_once_with("\u3000新規仕入先 \t")
        listing.assert_called_once_with(include_inactive=True)
        self.assertEqual(self.rows(window), [("新規仕入先", "有効")])
        self.assertEqual(window.name_var.get(), "")
        self.assertIn("登録しました", window.status_var.get())
        self.showerror.assert_not_called()
        with closing(SupplierStore(self.database)) as store:
            self.assertEqual([item.name for item in store.list_suppliers()], ["新規仕入先"])

    def test_invalid_and_duplicate_names_preserve_input_and_database(self):
        with closing(SupplierStore(self.database)) as store:
            store.add_supplier("重複")
            inactive = store.add_supplier("無効重複")
            store.deactivate_supplier(inactive.id)
        window = self.open_window()
        for name in ("", " \t\u3000", "名" * 101, "A\0B", " 重複 ", "無効重複"):
            with self.subTest(name=repr(name)):
                before = self.database.read_bytes()
                rows = self.rows(window)
                window.name_var.set(name)
                window.save_button.invoke()
                self.assertEqual(window.name_var.get(), name)
                self.assertEqual(self.database.read_bytes(), before)
                self.assertEqual(self.rows(window), rows)
                self.assertIn("仕入先", self.error_text())
                self.assertFalse(window.save_button.instate(["disabled"]))
                self.assertIs(self.showerror.call_args.kwargs["parent"], window)
        self.assertEqual(self.showerror.call_count, 6)

    def test_failed_commit_rolls_back_and_preserves_input_without_retrying(self):
        window = self.open_window()
        window.name_var.set("保存失敗")
        before = self.database.read_bytes()

        def deny_commit(action, argument, *unused):
            return (sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_TRANSACTION and argument == "COMMIT"
                    else sqlite3.SQLITE_OK)

        window.store._connection.set_authorizer(deny_commit)
        try:
            window.add_supplier()
        finally:
            window.store._connection.set_authorizer(None)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(window.store.list_suppliers(include_inactive=True), [])
        self.assertFalse(window.store._connection.in_transaction)
        self.assertEqual(window.name_var.get(), "保存失敗")
        self.assertIn("保存結果を確認できません", self.error_text())
        with patch.object(window.store, "add_supplier") as add:
            window.add_supplier()
            add.assert_not_called()
        self.assertTrue(window.save_button.instate(["disabled"]))

    def test_busy_error_keeps_input_and_allows_retry(self):
        window = self.open_window()
        window.name_var.set("再試行")
        before = self.database.read_bytes()
        with patch.object(window.store, "add_supplier", side_effect=schema.DatabaseBusyError(schema.DB_BUSY_MESSAGE)):
            window.add_supplier()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(window.name_var.get(), "再試行")
        self.assertIn(schema.DB_BUSY_MESSAGE, self.error_text())
        self.assertFalse(window.save_button.instate(["disabled"]))
        window.add_supplier()
        self.assertEqual(self.rows(window), [("再試行", "有効")])

    def test_reentrant_save_and_close_during_save_are_ignored(self):
        window = self.open_window()
        window.name_var.set("一度だけ")
        original = window.store.add_supplier

        def reentrant(name):
            self.assertTrue(window.save_button.instate(["disabled"]))
            self.assertTrue(window.close_button.instate(["disabled"]))
            window.add_supplier()
            window.close()
            self.assertTrue(window.winfo_exists())
            return original(name)

        with patch.object(window.store, "add_supplier", side_effect=reentrant) as add:
            window.add_supplier()
        add.assert_called_once_with("一度だけ")
        self.assertEqual(self.rows(window), [("一度だけ", "有効")])

    def test_error_popup_cannot_reenter_save_or_close(self):
        window = self.open_window()
        window.name_var.set(" ")

        def popup(*args, **kwargs):
            window.add_supplier()
            window.close()

        self.showerror.side_effect = popup
        with patch.object(window.store, "add_supplier", wraps=window.store.add_supplier) as add:
            window.add_supplier()
        add.assert_called_once_with(" ")
        self.assertTrue(window.winfo_exists())
        self.assertFalse(window.close_button.instate(["disabled"]))

    def test_refresh_failure_reports_committed_save_and_blocks_replay(self):
        window = self.open_window()
        window.name_var.set("保存済み")
        with patch.object(window.store, "list_suppliers", side_effect=sqlite3.OperationalError("read failed")):
            window.add_supplier()
        self.assertIn("登録は完了", self.error_text())
        self.assertIn("一覧の更新に失敗", self.error_text())
        self.assertEqual(window.name_var.get(), "")
        with patch.object(window.store, "add_supplier") as add:
            window.add_supplier()
            add.assert_not_called()
        window.close()
        reopened = self.open_window()
        self.assertEqual(self.rows(reopened), [("保存済み", "有効")])

    def test_uncertain_save_result_keeps_input_and_never_replays(self):
        window = self.open_window()
        window.name_var.set("応答不明")
        original = window.store.add_supplier

        def lost_response(name):
            original(name)
            raise OSError("lost response")

        with patch.object(window.store, "add_supplier", side_effect=lost_response) as add:
            window.add_supplier()
            window.add_supplier()
        add.assert_called_once_with("応答不明")
        self.assertEqual(window.name_var.get(), "応答不明")
        self.assertIn("再登録せず", self.error_text())
        window.close()
        self.assertEqual(self.rows(self.open_window()), [("応答不明", "有効")])

    def test_unspecified_relative_and_production_paths_never_connect(self):
        production = WORKSPACE / "inventory.sqlite3"
        for path in (None, "", "relative.sqlite3", production, self.directory / "INVENTORY.SQLITE3"):
            with self.subTest(path=str(path)), patch("procurement_gui.SupplierStore") as store, \
                    patch.object(Path, "is_file", side_effect=AssertionError("must reject before filesystem check")):
                self.assertIsNone(procurement_gui.open_procurement_window(self.root, path))
                store.assert_not_called()
        with patch("procurement_gui.SupplierStore") as store:
            with self.assertRaises(TypeError):
                procurement_gui.open_procurement_window(self.root)
            store.assert_not_called()

    def test_rename_uses_selected_id_and_current_name_without_reusing_registration_input(self):
        window = self.open_window()
        other = window.store.add_supplier("別の仕入先")
        supplier = window.store.add_supplier("変更前")
        window.name_var.set("登録用の入力を保持")
        for inactive in (False, True):
            with self.subTest(inactive=inactive):
                if inactive:
                    supplier = window.store.deactivate_supplier(supplier.id)
                window._refresh_suppliers()
                window.tree.selection_set(str(supplier.id))
                window.tree.item(str(supplier.id), values=("表示名からIDを推測しない", "無効"))
                raw = "\u3000変更後" + str(inactive) + " \t"
                with patch("procurement_gui.simpledialog.askstring", return_value=raw) as dialog, \
                        patch.object(window.store, "rename_supplier", wraps=window.store.rename_supplier) as rename:
                    window.rename_button.invoke()
                dialog.assert_called_once_with(
                    "仕入先の名称変更", "変更後の仕入先名：", initialvalue=supplier.name, parent=window)
                rename.assert_called_once_with(supplier.id, raw)
                supplier = next(item for item in window.store.list_suppliers(include_inactive=True)
                                if item.id == supplier.id)
                self.assertEqual(supplier.name, raw.strip())
                self.assertEqual(supplier.is_active, not inactive)
                self.assertEqual(window.tree.item(str(supplier.id), "values"),
                                 (raw.strip(), "無効" if inactive else "有効"))
                self.assertEqual(window.name_var.get(), "登録用の入力を保持")
                self.assertIn(other, window.store.list_suppliers())

    def test_rename_cancel_same_duplicate_and_invalid_names_preserve_database(self):
        window = self.open_window()
        supplier = window.store.add_supplier("元の名前")
        window.store.add_supplier("重複")
        inactive = window.store.add_supplier("無効重複")
        window.store.deactivate_supplier(inactive.id)
        window._refresh_suppliers()
        for name in (None, "元の名前", " \u3000元の名前\t", "", " \t\u3000", "名" * 101,
                     "A\0B", " 重複 ", "無効重複"):
            with self.subTest(name=repr(name)):
                window.tree.selection_set(str(supplier.id))
                window.status_var.set("")
                self.showerror.reset_mock()
                before = self.database.read_bytes()
                changes = window.store._connection.total_changes
                with patch("procurement_gui.simpledialog.askstring", return_value=name), \
                        patch.object(window.store, "rename_supplier", wraps=window.store.rename_supplier) as rename:
                    window.rename_button.invoke()
                if name is None:
                    rename.assert_not_called()
                else:
                    rename.assert_called_once_with(supplier.id, name)
                self.assertEqual(self.database.read_bytes(), before)
                self.assertEqual(window.store._connection.total_changes, changes)
                self.assertEqual(window.tree.item(str(supplier.id), "values"), (supplier.name, "有効"))
                if name is not None and name.strip() != supplier.name:
                    self.assertIn("仕入先", self.error_text())
                    self.assertNotIn("しました", window.status_var.get())
                else:
                    self.showerror.assert_not_called()
                self.assertFalse(window.rename_button.instate(["disabled"]))

    def test_rename_deactivate_and_reactivate_preserve_id_and_past_snapshots(self):
        window = self.open_window()
        supplier = window.store.add_supplier("過去の仕入先名")
        connection = window.store._connection
        with connection:
            connection.execute("INSERT INTO products VALUES ('A', '商品', 6, 0, 0)")
            connection.execute("""
                INSERT INTO product_revisions
                    (product_code, operation, business_date, recorded_at, name, case_size, reorder_point)
                VALUES ('A', 'create', '2026-11-12', '2026-11-12T00:00:00Z', '商品', 6, 0)
            """)
        with closing(ReceiptStore(self.database)) as receipts:
            receipts.receive("A", 1, 0, supplier_id=supplier.id, purchase_total_yen=100)
            receipt = connection.execute("SELECT max(id) FROM stock_movements").fetchone()[0]
            receipts.revise_procurement(receipt, expected_revision_no=0,
                                       purchase_total_yen=200, reason="金額訂正")
        tables = ("products", "product_revisions", "stock_movements",
                  "receipt_procurement_revisions", "sqlite_sequence")
        before = {table: connection.execute(f"SELECT * FROM {table}").fetchall() for table in tables}
        self.assertEqual([row["supplier_name_snapshot"] for row in before["receipt_procurement_revisions"]],
                         [supplier.name, supplier.name])
        window._refresh_suppliers()
        for operation, state in (("rename", "有効"), ("deactivate", "無効"), ("reactivate", "有効")):
            with self.subTest(operation=operation):
                window.tree.selection_set(str(supplier.id))
                with patch("procurement_gui.simpledialog.askstring", return_value="新しい仕入先名"), \
                        patch("procurement_gui.messagebox.askyesno", return_value=True):
                    getattr(window, operation + "_button").invoke()
                self.assertEqual(window.tree.get_children(), (str(supplier.id),))
                self.assertEqual(self.rows(window), [("新しい仕入先名", state)])
                self.assertIn({"rename": "名称変更", "deactivate": "無効化", "reactivate": "再有効化"}[operation],
                              window.status_var.get())
                self.assertEqual({table: connection.execute(f"SELECT * FROM {table}").fetchall()
                                  for table in tables}, before)
                self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.showerror.assert_not_called()

    def test_deactivation_confirmation_cancel_preserves_database(self):
        window = self.open_window()
        supplier = window.store.add_supplier("変更しない")
        window._refresh_suppliers()
        window.tree.selection_set(str(supplier.id))
        before = self.database.read_bytes()
        for answer in (False, None):
            with self.subTest(answer=answer), \
                    patch("procurement_gui.messagebox.askyesno", return_value=answer) as confirm, \
                    patch.object(window.store, "deactivate_supplier") as deactivate:
                window.deactivate_button.invoke()
                deactivate.assert_not_called()
                confirm.assert_called_once_with(
                    "仕入先の無効化", "仕入先『変更しない』を無効化しますか？", parent=window, default="no")
                self.assertEqual(self.database.read_bytes(), before)
                self.assertEqual(self.rows(window), [(supplier.name, "有効")])
        self.showerror.assert_not_called()

    def test_missing_selection_and_wrong_state_do_not_save_or_reenter_from_error(self):
        window = self.open_window()
        active = window.store.add_supplier("有効")
        inactive = window.store.add_supplier("無効")
        window.store.deactivate_supplier(inactive.id)
        window._refresh_suppliers()
        window.tree.insert("", "end", iid="999", values=("存在しない", "有効"))
        before = self.database.read_bytes()

        def popup(*args, **kwargs):
            self.assertTrue(window._busy)
            window.add_supplier()
            for operation in ("rename", "deactivate", "reactivate"):
                window.change_supplier(operation)
            window.close()

        self.showerror.side_effect = popup
        with patch.object(window.store, "rename_supplier") as rename, \
                patch.object(window.store, "deactivate_supplier") as deactivate, \
                patch.object(window.store, "reactivate_supplier") as reactivate, \
                patch.object(window.store, "add_supplier") as add, \
                patch("procurement_gui.simpledialog.askstring") as dialog, \
                patch("procurement_gui.messagebox.askyesno") as confirm:
            cases = ((None, "rename"), (None, "deactivate"), (None, "reactivate"),
                     (active.id, "reactivate"), (inactive.id, "deactivate"), (999, "rename"))
            for selected, operation in cases:
                with self.subTest(selected=selected, operation=operation):
                    window.tree.selection_set(() if selected is None else str(selected))
                    window.change_supplier(operation)
                    self.assertEqual(self.database.read_bytes(), before)
                    self.assertNotIn("しました", window.status_var.get())
            for mock in (rename, deactivate, reactivate, add, dialog, confirm):
                mock.assert_not_called()
        self.assertEqual(self.showerror.call_count, len(cases))
        self.assertTrue(window.winfo_exists())

    def test_dialog_and_save_reentry_and_repeated_operations_are_ignored(self):
        window = self.open_window()

        def reenter():
            for button in (window.save_button, window.rename_button, window.deactivate_button,
                           window.reactivate_button, window.close_button):
                self.assertTrue(button.instate(["disabled"]))
            window.add_supplier()
            for operation in ("rename", "deactivate", "reactivate"):
                window.change_supplier(operation)
            window.close()
            self.assertTrue(window.winfo_exists())

        for operation in ("rename", "deactivate", "reactivate"):
            with self.subTest(operation=operation):
                supplier = window.store.add_supplier(operation)
                if operation == "reactivate":
                    window.store.deactivate_supplier(supplier.id)
                window._refresh_suppliers()
                window.tree.selection_set(str(supplier.id))
                original = getattr(window.store, operation + "_supplier")

                def save(*args):
                    reenter()
                    return original(*args)

                def dialog(*args, **kwargs):
                    reenter()
                    return "変更後" if operation == "rename" else True

                with patch("procurement_gui.simpledialog.askstring", side_effect=dialog), \
                        patch("procurement_gui.messagebox.askyesno", side_effect=dialog), \
                        patch.object(window.store, operation + "_supplier", side_effect=save) as saving, \
                        patch.object(window.store, "add_supplier") as add:
                    getattr(window, operation + "_button").invoke()
                    window.change_supplier(operation)
                    self.assertEqual(saving.call_count, 1)
                    add.assert_not_called()
                self.assertFalse(window._busy)
                self.assertFalse(window.close_button.instate(["disabled"]))

    def test_change_commit_failure_rolls_back_and_blocks_further_writes(self):
        for operation in ("rename", "deactivate", "reactivate"):
            with self.subTest(operation=operation):
                window = self.open_window()
                supplier = window.store.add_supplier(operation)
                if operation == "reactivate":
                    window.store.deactivate_supplier(supplier.id)
                window._refresh_suppliers()
                window.tree.selection_set(str(supplier.id))
                before = self.database.read_bytes()
                rows = self.rows(window)

                def deny_commit(action, argument, *unused):
                    return (sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_TRANSACTION and argument == "COMMIT"
                            else sqlite3.SQLITE_OK)

                window.store._connection.set_authorizer(deny_commit)
                try:
                    with patch("procurement_gui.simpledialog.askstring", return_value="変更後"), \
                            patch("procurement_gui.messagebox.askyesno", return_value=True):
                        window.change_supplier(operation)
                finally:
                    window.store._connection.set_authorizer(None)
                self.assertEqual(self.database.read_bytes(), before)
                self.assertEqual(self.rows(window), rows)
                self.assertFalse(window.store._connection.in_transaction)
                self.assertIn("保存結果を確認できません", self.error_text())
                for button in (window.save_button, window.rename_button,
                               window.deactivate_button, window.reactivate_button):
                    self.assertTrue(button.instate(["disabled"]))
                with patch.object(window.store, "list_suppliers") as listing, \
                        patch.object(window.store, "add_supplier") as add:
                    for action in ("rename", "deactivate", "reactivate"):
                        window.change_supplier(action)
                    window.add_supplier()
                    listing.assert_not_called()
                    add.assert_not_called()
                window.close()

    def test_change_uncertain_response_is_not_replayed(self):
        for operation in ("rename", "deactivate", "reactivate"):
            with self.subTest(operation=operation):
                window = self.open_window()
                supplier = window.store.add_supplier(operation)
                if operation == "reactivate":
                    window.store.deactivate_supplier(supplier.id)
                window._refresh_suppliers()
                window.tree.selection_set(str(supplier.id))
                original = getattr(window.store, operation + "_supplier")

                def lost_response(*args):
                    original(*args)
                    raise OSError("lost response")

                with patch("procurement_gui.simpledialog.askstring", return_value="変更後"), \
                        patch("procurement_gui.messagebox.askyesno", return_value=True), \
                        patch.object(window.store, operation + "_supplier", side_effect=lost_response) as saving:
                    window.change_supplier(operation)
                    window.change_supplier(operation)
                    self.assertEqual(saving.call_count, 1)
                self.assertIn("再実行せず", self.error_text())
                window.close()
                reopened = self.open_window()
                self.assertEqual(reopened.tree.item(str(supplier.id), "values"),
                                 ("変更後" if operation == "rename" else supplier.name,
                                  "無効" if operation == "deactivate" else "有効"))
                reopened.close()

    def test_change_read_failure_and_busy_save_allow_safe_retry(self):
        window = self.open_window()
        for operation in ("rename", "deactivate", "reactivate"):
            with self.subTest(operation=operation):
                supplier = window.store.add_supplier(operation)
                if operation == "reactivate":
                    window.store.deactivate_supplier(supplier.id)
                window._refresh_suppliers()
                window.tree.selection_set(str(supplier.id))
                before = self.database.read_bytes()
                with patch.object(window.store, "list_suppliers", side_effect=OSError("read failed")), \
                        patch("procurement_gui.simpledialog.askstring") as dialog, \
                        patch("procurement_gui.messagebox.askyesno") as confirm:
                    window.change_supplier(operation)
                    dialog.assert_not_called()
                    confirm.assert_not_called()
                self.assertFalse(window._blocked)
                with patch("procurement_gui.simpledialog.askstring", return_value="変更後" + operation), \
                        patch("procurement_gui.messagebox.askyesno", return_value=True):
                    with patch.object(window.store, operation + "_supplier",
                                      side_effect=schema.DatabaseBusyError(schema.DB_BUSY_MESSAGE)):
                        window.change_supplier(operation)
                    self.assertEqual(self.database.read_bytes(), before)
                    self.assertIn(schema.DB_BUSY_MESSAGE, self.error_text())
                    self.assertFalse(window._blocked)
                    self.assertNotIn("しました", window.status_var.get())
                    window.change_supplier(operation)
                self.assertIn("しました", window.status_var.get())

    def test_change_refresh_failure_reports_saved_operation_and_prevents_replay(self):
        for operation in ("rename", "deactivate", "reactivate"):
            with self.subTest(operation=operation):
                window = self.open_window()
                supplier = window.store.add_supplier(operation)
                if operation == "reactivate":
                    window.store.deactivate_supplier(supplier.id)
                window._refresh_suppliers()
                window.tree.selection_set(str(supplier.id))
                window.name_var.set("登録用入力を保持")
                current = window.store.list_suppliers(include_inactive=True)
                with patch("procurement_gui.simpledialog.askstring", return_value="変更後"), \
                        patch("procurement_gui.messagebox.askyesno", return_value=True), \
                        patch.object(window.store, "list_suppliers",
                                     side_effect=[current, sqlite3.OperationalError("refresh failed")]), \
                        patch.object(window.store, operation + "_supplier",
                                     wraps=getattr(window.store, operation + "_supplier")) as saving:
                    window.change_supplier(operation)
                    window.change_supplier(operation)
                    self.assertEqual(saving.call_count, 1)
                self.assertIn("完了しましたが、一覧の更新に失敗", self.error_text())
                self.assertTrue(window._blocked)
                self.assertEqual(window.name_var.get(), "登録用入力を保持")
                self.assertFalse(window.close_button.instate(["disabled"]))
                window.close()
                reopened = self.open_window()
                self.assertEqual(reopened.tree.item(str(supplier.id), "values"),
                                 ("変更後" if operation == "rename" else supplier.name,
                                  "無効" if operation == "deactivate" else "有効"))
                reopened.close()

    def test_destroy_during_dialog_does_not_save_and_releases_connection(self):
        for operation in ("rename", "deactivate"):
            with self.subTest(operation=operation):
                window = self.open_window()
                supplier = window.store.add_supplier(operation)
                window._refresh_suppliers()
                window.tree.selection_set(str(supplier.id))
                before = self.database.read_bytes()

                def destroy(*args, **kwargs):
                    window.destroy()
                    return "変更後" if operation == "rename" else True

                with patch("procurement_gui.simpledialog.askstring", side_effect=destroy), \
                        patch("procurement_gui.messagebox.askyesno", side_effect=destroy), \
                        patch.object(window.store, operation + "_supplier") as saving:
                    window.change_supplier(operation)
                    saving.assert_not_called()
                self.assertEqual(self.database.read_bytes(), before)
                with self.assertRaises(sqlite3.ProgrammingError):
                    window.store.list_suppliers()

    def test_standard_rename_dialog_accepts_enter_once_without_registering(self):
        self.root.deiconify()
        window = self.open_window()
        supplier = window.store.add_supplier("ダイアログの初期名称")
        window._refresh_suppliers()
        window.tree.selection_set(str(supplier.id))
        window.name_var.set("登録用入力を保持")
        outcomes = []

        def accept_dialog():
            dialog = next((child for child in window.winfo_children() if isinstance(child, tk.Toplevel)), None)
            try:
                self.assertIsNotNone(dialog)
                self.assertEqual(dialog.entry.get(), supplier.name)
                self.assertFalse(any(tag.startswith("HistoryEnter:") for tag in dialog.entry.bindtags()))
                dialog.entry.delete(0, "end")
                dialog.entry.insert(0, "Enterで名称変更")
                dialog.entry.focus_force()
                self.pump()
                self.assertEqual(self.root.focus_get(), dialog.entry)
                dialog.entry.event_generate("<Return>")
                self.assertFalse(dialog.winfo_exists())
                outcomes.append("accepted")
            except Exception as exc:
                outcomes.append(exc)
                if dialog is not None and dialog.winfo_exists():
                    dialog.cancel()

        callback = self.root.after(50, accept_dialog)
        try:
            with patch.object(window.store, "rename_supplier", wraps=window.store.rename_supplier) as rename, \
                    patch.object(window.store, "add_supplier") as add:
                window.rename_button.invoke()
                window.rename_button.focus_force()
                self.pump()
                window.rename_button.event_generate("<KeyRelease-Return>")
                self.pump()
                self.assertEqual(outcomes, ["accepted"])
                rename.assert_called_once_with(supplier.id, "Enterで名称変更")
                add.assert_not_called()
            self.assertEqual(self.rows(window), [("Enterで名称変更", "有効")])
            self.assertEqual(window.name_var.get(), "登録用入力を保持")
        finally:
            self.root.after_cancel(callback)
            window.close()
            self.root.withdraw()

    def test_missing_file_is_not_created_or_connected(self):
        missing = self.directory / "missing.sqlite3"
        self.root.store.db_path = missing
        with patch("procurement_gui.SupplierStore") as store:
            self.assertIsNone(procurement_gui.open_procurement_window(self.root, missing))
            store.assert_not_called()
        self.assertFalse(missing.exists())
        self.assertIn("見つかりません", self.error_text())

    def test_v1_is_rejected_read_only_without_changes(self):
        v1 = self.directory / "explicit-v1.sqlite3"
        schema.open_database(v1).close()
        self.root.store.db_path = v1
        before = v1.read_bytes()
        files = set(self.directory.iterdir())
        with patch("schema._connect", wraps=schema._connect) as connect:
            self.assertIsNone(procurement_gui.open_procurement_window(self.root, v1))
        self.assertEqual([call.args[1] for call in connect.call_args_list], ["ro"])
        self.assertEqual(v1.read_bytes(), before)
        self.assertEqual(set(self.directory.iterdir()), files)
        self.assertIn("v2 DBが必要", self.error_text())

    def test_initial_list_failure_closes_connection_and_removes_partial_window(self):
        store = SupplierStore(self.database)
        children = set(self.root.winfo_children())
        with patch("procurement_gui.SupplierStore", return_value=store), \
                patch.object(store, "list_suppliers", side_effect=sqlite3.OperationalError("read failed")), \
                patch.object(store, "close", wraps=store.close) as close:
            self.assertIsNone(procurement_gui.open_procurement_window(self.root, self.database))
            close.assert_called_once_with()
        self.assertEqual(set(self.root.winfo_children()), children)
        with self.assertRaises(sqlite3.ProgrammingError):
            store.list_suppliers()

    def test_widget_failure_closes_connection_and_removes_partial_window(self):
        store = SupplierStore(self.database)
        children = set(self.root.winfo_children())
        with patch("procurement_gui.SupplierStore", return_value=store), \
                patch("procurement_gui.ttk.Treeview", side_effect=tk.TclError("widget failed")), \
                patch.object(store, "close", wraps=store.close) as close:
            self.assertIsNone(procurement_gui.open_procurement_window(self.root, self.database))
            close.assert_called_once_with()
        self.assertEqual(set(self.root.winfo_children()), children)

    def test_close_releases_once_and_ignores_operations_after_destroy(self):
        window = self.open_window()
        with patch.object(window.store, "close", wraps=window.store.close) as close:
            window.close_button.invoke()
            window.close()
            window.destroy()
            window.add_supplier()
            for operation in ("rename", "deactivate", "reactivate"):
                window.change_supplier(operation)
            close.assert_called_once_with()
        self.pump()
        with self.assertRaises(sqlite3.ProgrammingError):
            window.store.list_suppliers()
        self.showerror.assert_not_called()

    def test_native_window_close_releases_connection(self):
        window = self.open_window()
        self.root.tk.call("destroy", window._w)
        with self.assertRaises(sqlite3.ProgrammingError):
            window.store.list_suppliers()
        window.add_supplier()
        for operation in ("rename", "deactivate", "reactivate"):
            window.change_supplier(operation)

    def test_parent_destroy_releases_connection(self):
        window = self.open_window()
        self.close_root()
        with self.assertRaises(sqlite3.ProgrammingError):
            window.store.list_suppliers()
        window.add_supplier()
        for operation in ("rename", "deactivate", "reactivate"):
            window.change_supplier(operation)

    def test_enter_does_not_save_or_reach_parent(self):
        self.root.deiconify()
        window = self.open_window()
        window.name_var.set("Enterでは保存しない")
        sequences = ("<Return>", "<KeyRelease-Return>", "<KP_Enter>", "<KeyRelease-KP_Enter>")
        keypad = (("<Return>", {"state": 0x20000}),
                  ("<KeyRelease-Return>", {"state": 0x20000})) if (
                      self.root.tk.call("tk", "windowingsystem") == "win32") else (
                          ("<KP_Enter>", {}), ("<KeyRelease-KP_Enter>", {}))
        events = (("<Return>", {}), ("<KeyRelease-Return>", {}), *keypad)
        previous = {sequence: self.root.bind_all(sequence) for sequence in sequences}
        commands = []
        escaped = []
        tags = window.save_button.bindtags()
        try:
            for sequence in sequences:
                commands.append(self.root.bind_all(sequence, lambda _event: escaped.append(True)))
            self.assertTrue(window.winfo_viewable())
            window.save_button.focus_force()
            self.pump()
            self.assertEqual(self.root.focus_get(), window.save_button)
            self.assertIn("all", tags)

            # 同じボタンで遮断を迂回し、各イベントがall監視へ届くことを確認する。
            window.save_button.bindtags(("all",))
            for sequence, options in events:
                with self.subTest(phase="control", sequence=sequence, options=options):
                    escaped.clear()
                    window.save_button.event_generate(sequence, **options)
                    self.pump()
                    self.assertEqual(escaped, [True])
            window.save_button.bindtags(tags)
            escaped.clear()

            with patch.object(window.store, "add_supplier") as add, \
                    patch.object(window.store, "rename_supplier") as rename, \
                    patch.object(window.store, "deactivate_supplier") as deactivate, \
                    patch.object(window.store, "reactivate_supplier") as reactivate, \
                    patch.object(window, "change_supplier") as change, \
                    patch("procurement_gui.simpledialog.askstring") as dialog, \
                    patch("procurement_gui.messagebox.askyesno") as confirm, \
                    patch.object(window, "receive_stock") as receive_action, \
                    patch.object(window.receipt_store, "receive") as receive:
                for button in (window.save_button, window.rename_button,
                               window.deactivate_button, window.reactivate_button, window.receipt_button,
                               window.receipt_product_label, window.receipt_cases_entry,
                               window.receipt_units_entry, window.receipt_total_entry, window.receipt_supplier_combo):
                    button.focus_force()
                    self.pump()
                    for sequence, options in events:
                        with self.subTest(phase="isolated", button=button, sequence=sequence, options=options):
                            self.assertEqual(self.root.focus_get(), button)
                            button.event_generate(sequence, **options)
                            self.pump()
                            for mock in (add, rename, deactivate, reactivate, change, dialog, confirm,
                                         receive_action, receive):
                                mock.assert_not_called()
                            self.assertEqual(escaped, [])
            self.assertEqual(window.name_var.get(), "Enterでは保存しない")
        finally:
            window.save_button.bindtags(tags)
            for sequence, script in previous.items():
                self.root.tk.call("bind", "all", sequence, script)
            for command in commands:
                self.root.deletecommand(command)
            window.close()
            self.root.withdraw()

    def receipt_window(self):
        # 既存v2テストと同じ方法で、新規の使い捨てDBに商品と商品版を用意する。
        with closing(schema._connect(self.database, "rw")) as connection, connection:
            connection.execute("INSERT INTO products VALUES ('A', 'ノート', 6, 0, 0)")
            connection.execute("""
                INSERT INTO product_revisions
                    (product_code, operation, business_date, recorded_at, name, case_size, reorder_point)
                VALUES ('A', 'create', '2026-11-12', '2026-11-12T00:00:00Z', 'ノート', 6, 0)
            """)
        window = self.open_window("A")
        self.fill_receipt(window)
        return window

    def fill_receipt(self, window, *, cases="1", units="2", total=""):
        for variable, value in ((window.receipt_cases_var, cases),
                                (window.receipt_units_var, units), (window.receipt_total_var, total)):
            variable.set(value)

    def receipt_input(self, window):
        return tuple(variable.get() for variable in (
            window.receipt_product_var, window.receipt_cases_var,
            window.receipt_units_var, window.receipt_total_var)) + (window.receipt_supplier_combo.get(),)

    def receipt_snapshot(self, window):
        return {table: [tuple(row) for row in window.receipt_store._connection.execute(f"SELECT * FROM {table}")]
                for table in ("products", "product_revisions", "stock_movements", "suppliers",
                              "receipt_procurement_revisions", "sqlite_sequence")}

    def home_window(self, selected="A", *, path=None):
        self.close_root()
        store = InventoryStore(self.database if path is None else path)
        self.addCleanup(store.close)
        store.add_product("A", "ノート", 6, 0)
        store.add_product("B", "赤ペン", 12, 0)
        self.root = InventoryApp(store, db_kind="test")
        self.root.ime_input.backend = FakeIme()
        if selected is not None:
            self.root.tree.selection_set(selected)
            self.root._on_select()
        self.pump()
        return self.root

    def home_input(self):
        return tuple(variable.get() for variable in (
            self.root.code_var, self.root.name_var, self.root.case_size_var, self.root.reorder_point_var,
            self.root.ship_quantity_var))

    def test_home_entry_uses_one_database_saved_product_and_refreshes_stock_and_history(self):
        home = self.home_window()
        home.code_var.set("未保存コード")
        home.name_var.set("未保存名称")
        home.case_size_var.set("99")
        editor = self.home_input()
        history = home.open_history("stock")
        self.assertEqual(history.tree.get_children(), ())
        with patch("schema._connect", wraps=schema._connect) as connect, \
                patch("schema._initialize_empty") as initialize, patch("schema.migrate_database") as migrate:
            home.procurement_button.invoke()
            window = home._procurement_window
            self.assertIsNotNone(window)
            self.assertEqual(len(connect.call_args_list), 4)
            self.assertTrue(all(Path(call.args[0]).resolve() == self.database.resolve()
                                for call in connect.call_args_list))
            initialize.assert_not_called()
            migrate.assert_not_called()
        self.assertEqual((window.receipt_code_var.get(), window.receipt_product_var.get(),
                          window.receipt_case_size_var.get()), ("A", "ノート", "6"))
        for label in (window.receipt_code_label, window.receipt_product_label, window.receipt_case_size_label):
            self.assertEqual(label.winfo_class(), "TLabel")
        self.assertFalse(hasattr(window, "receipt_product_combo"))
        for store in (home.store, window.store, window.receipt_store):
            self.assertEqual(Path(store._connection.execute("PRAGMA database_list").fetchone()[2]).resolve(),
                             self.database.resolve())
        supplier = window.store.add_supplier("統合仕入先")
        window.refresh_receipt_choices()
        window.receipt_supplier_combo.current(1)
        self.fill_receipt(window, total="0")
        window.receipt_button.invoke()
        self.pump()
        self.assertEqual(home.store.get_product("A").stock, 8)
        self.assertEqual(home.store.get_product("B").stock, 0)
        self.assertEqual(int(home.tree.item("A", "values")[3]), 8)
        self.assertEqual(int(home.tree.item("B", "values")[3]), 0)
        self.assertEqual(home.stock_number_var.get(), "8")
        self.assertEqual(self.home_input(), editor)
        self.assertEqual(home._loaded_product.stock, 8)
        self.assertEqual(home._loaded_product.case_size, 6)
        self.assertEqual(len(history.tree.get_children()), 1)
        movement = home.store._connection.execute("SELECT * FROM stock_movements").fetchone()
        self.assertEqual((movement["product_code"], movement["quantity_delta"],
                          movement["case_size_at_receipt"], movement["purchase_total_yen"]), ("A", 8, 6, 0))
        revision = home.store._connection.execute("""
            SELECT receipt_movement_id, revision_no, supplier_id, supplier_name_snapshot, purchase_total_yen
            FROM receipt_procurement_revisions
        """).fetchone()
        self.assertEqual(tuple(revision), (movement["id"], 0, supplier.id, supplier.name, 0))
        self.assertFalse(home._stock_operation_active)
        self.showerror.assert_not_called()

    def test_home_unselected_product_disables_receipts_but_keeps_supplier_management(self):
        home = self.home_window(None)
        home.code_var.set("A")
        home.name_var.set("入力中の商品")
        window = home.open_procurement()
        self.assertIsNone(window.product)
        self.assertIn("商品未選択", window.receipt_code_var.get())
        self.assertIn("ホームで商品を選択", window.receipt_product_var.get())
        self.assertTrue(window.receipt_button.instate(["disabled"]))
        before = self.database.read_bytes()
        with patch.object(window.receipt_store, "receive") as receive:
            window.receipt_button.invoke()
            window.receive_stock()
            receive.assert_not_called()
        self.assertEqual(self.database.read_bytes(), before)
        window.name_var.set("未選択でも仕入先を登録")
        window.save_button.invoke()
        self.assertEqual(self.rows(window), [("未選択でも仕入先を登録", "有効")])
        self.assertEqual(home.code_var.get(), "A")
        self.assertIsNone(home._editing_code)

    def test_home_reuses_window_keeps_target_and_reopening_uses_new_selection(self):
        home = self.home_window()
        first = home.open_procurement()
        self.fill_receipt(first, cases="3", total="123")
        home.tree.selection_set("B")
        home._on_select()
        self.pump()
        with patch.object(first, "lift", wraps=first.lift) as lift:
            self.assertIs(home.open_procurement(), first)
            lift.assert_called_once_with()
        self.assertEqual(first.product.code, "A")
        first.receive_stock()
        self.assertEqual(home.store.get_product("A").stock, 20)
        self.assertEqual(home.store.get_product("B").stock, 0)
        self.assertEqual(home._editing_code, "B")
        self.assertEqual(home.name_var.get(), "赤ペン")
        self.assertEqual(home.stock_number_var.get(), "0")
        first.close()
        second = home.open_procurement()
        self.assertIsNot(second, first)
        self.assertEqual((second.product.code, second.product.name, second.product.case_size), ("B", "赤ペン", 12))
        self.assertEqual(self.receipt_input(second), ("赤ペン", "", "", "", "未指定"))
        self.assertEqual(len([child for child in home.winfo_children()
                              if isinstance(child, procurement_gui._ProcurementWindow)]), 1)

    def test_home_new_product_draft_survives_receipt_for_previously_selected_product(self):
        home = self.home_window()
        window = home.open_procurement()
        home.new_product()
        self.pump()
        home.code_var.set("NEW")
        home.name_var.set("新商品を入力中")
        home.case_size_var.set("24")
        home.reorder_point_var.set("3")
        draft = self.home_input()
        self.fill_receipt(window)
        window.receive_stock()
        self.pump()
        self.assertEqual(self.home_input(), draft)
        self.assertIsNone(home._editing_code)
        self.assertIsNone(home._loaded_product)
        self.assertEqual(int(home.tree.item("A", "values")[3]), 8)
        self.assertEqual([product.code for product in home.store.list_products()], ["A", "B"])

    def test_home_unsaved_editor_keeps_optimistic_master_checks_after_receipt(self):
        home = self.home_window()
        window = home.open_procurement()
        home.name_var.set("未保存編集")
        home.store.update_product("A", "別操作で保存した名称", 6, 0)
        self.fill_receipt(window)
        window.receive_stock()
        self.assertEqual(home.name_var.get(), "未保存編集")
        self.assertEqual(home._loaded_product.name, "ノート")
        self.assertEqual(home._loaded_product.stock, 8)
        home.save_product()
        self.assertIn("他の画面で更新", self.error_text())
        self.assertEqual(home.store.get_product("A").name, "別操作で保存した名称")

    def test_home_case_size_conflict_preserves_input_and_does_not_refresh_as_success(self):
        home = self.home_window()
        window = home.open_procurement()
        self.fill_receipt(window)
        home.store.update_product("A", "ノート", 12, 0)
        before = self.receipt_snapshot(window)
        inputs = self.receipt_input(window)
        with patch.object(home, "refresh_after_stock_change", wraps=home.refresh_after_stock_change) as refresh, \
                patch.object(window.receipt_store, "receive", wraps=window.receipt_store.receive) as receive:
            window.receive_stock()
            receive.assert_called_once_with("A", "1", "2", expected_case_size=6,
                                            supplier_id=None, purchase_total_yen=None)
            refresh.assert_not_called()
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.receipt_input(window), inputs)
        self.assertEqual(window.receipt_case_size_var.get(), "6")
        self.assertIn("開き直してください", self.error_text())
        self.assertFalse(window._blocked)
        window.close()
        reopened = home.open_procurement()
        self.assertEqual(reopened.receipt_case_size_var.get(), "12")

    def test_home_update_failure_after_commit_blocks_replay_for_return_and_exception(self):
        home = self.home_window()
        for failure in (False, OSError("home refresh failed")):
            window = home.open_procurement()
            self.fill_receipt(window)
            before = home.store.get_product("A").stock
            with self.subTest(failure=str(failure)), \
                    patch.object(home, "refresh_after_stock_change", return_value=False,
                                 side_effect=failure if isinstance(failure, Exception) else None) as refresh, \
                    patch.object(window.receipt_store, "receive", wraps=window.receipt_store.receive) as receive:
                window.receive_stock()
                window.receive_stock()
                self.assertEqual(receive.call_count, 1)
                self.assertEqual(refresh.call_count, 1)
            self.assertEqual(home.store.get_product("A").stock, before + 8)
            self.assertIn("入荷登録は完了しましたが", self.error_text())
            self.assertTrue(window._blocked)
            self.assertTrue(window.receipt_button.instate(["disabled"]))
            self.assertFalse(home._stock_operation_active)
            window.close()

    def test_home_real_refresh_read_failure_retains_draft_and_reports_saved_result(self):
        home = self.home_window()
        window = home.open_procurement()
        home.name_var.set("未保存編集を保持")
        editor = self.home_input()
        self.fill_receipt(window)
        with patch.object(home.store, "get_product", side_effect=sqlite3.OperationalError("read failed")) as read:
            window.receive_stock()
            read.assert_called_once_with("A")
        self.assertEqual(self.home_input(), editor)
        self.assertEqual(home.stock_number_var.get(), "0")
        self.assertEqual(home.store.get_product("A").stock, 8)
        self.assertIn("入荷登録は完了しましたが", self.error_text())
        self.assertTrue(window._blocked)

    def test_home_save_failure_or_uncertain_response_never_updates_stock_as_success(self):
        home = self.home_window()
        window = home.open_procurement()
        self.fill_receipt(window)
        inputs = self.receipt_input(window)
        with patch.object(window.receipt_store, "receive", side_effect=schema.DatabaseBusyError(schema.DB_BUSY_MESSAGE)), \
                patch.object(home, "refresh_after_stock_change", wraps=home.refresh_after_stock_change) as refresh:
            window.receive_stock()
            refresh.assert_not_called()
        self.assertEqual(home.store.get_product("A").stock, 0)
        self.assertEqual(home.stock_number_var.get(), "0")
        self.assertEqual(self.receipt_input(window), inputs)
        original = window.receipt_store.receive

        def lost_response(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("lost response")

        with patch.object(window.receipt_store, "receive", side_effect=lost_response) as receive, \
                patch.object(home, "refresh_after_stock_change", wraps=home.refresh_after_stock_change) as refresh:
            window.receive_stock()
            window.receive_stock()
            self.assertEqual(receive.call_count, 1)
            refresh.assert_not_called()
        self.assertEqual(home.store.get_product("A").stock, 8)
        self.assertEqual(home.stock_number_var.get(), "0")
        self.assertEqual(self.receipt_input(window), inputs)
        self.assertTrue(window._blocked)
        self.assertFalse(home._stock_operation_active)

    def test_home_busy_guard_prevents_reentry_and_close_during_receipt(self):
        home = self.home_window()
        window = home.open_procurement()
        self.fill_receipt(window)
        original = window.receipt_store.receive

        def reenter(*args, **kwargs):
            self.assertTrue(home._stock_operation_active)
            self.assertTrue(home.procurement_button.instate(["disabled"]))
            home.receive_stock()
            home.save_product()
            self.assertIsNone(home.open_procurement())
            home.request_close()
            window.receive_stock()
            self.assertTrue(home.winfo_exists())
            return original(*args, **kwargs)

        with patch.object(window.receipt_store, "receive", side_effect=reenter) as receive, \
                patch.object(home.store, "receive") as home_receive:
            window.receive_stock()
            self.assertEqual(receive.call_count, 1)
            home_receive.assert_not_called()
        self.assertFalse(home._stock_operation_active)
        self.assertFalse(home.procurement_button.instate(["disabled"]))

    def test_home_v1_keeps_existing_receipts_and_disables_procurement_entry(self):
        home = self.home_window(path=self.directory / "new-v1-home.sqlite3")
        self.assertTrue(home.procurement_button.instate(["disabled"]))
        with patch("app.open_procurement_window") as opening:
            home.procurement_button.invoke()
            self.assertIsNone(home.open_procurement())
            opening.assert_not_called()
        home.receive_cases_var.set("1")
        home.receive_units_var.set("2")
        with patch("app.messagebox.showinfo"):
            home.receive_button.invoke()
        self.assertEqual(home.store.get_product("A").stock, 8)
        self.assertEqual(schema.validate_schema(home.store._connection), 1)

    def test_home_compact_layout_keeps_controls_visible_and_expands_listing(self):
        home = self.home_window()
        self.assertEqual((home.winfo_width(), home.winfo_height()), (960, 600))
        self.assertEqual(home.minsize(), (940, 560))
        self.assertEqual(int(home.tree.cget("height")), 6)
        self.assertEqual(tuple(home.tree.cget("columns")),
                         ("code", "name", "case_size", "stock", "reorder_point", "state"))
        self.assertEqual(str(home.tree.cget("selectmode")), "browse")
        self.assertTrue(home.tree.cget("yscrollcommand"))
        self.assertEqual(home.adjust_button.cget("text"), "在庫調整")
        self.assertEqual(home.procurement_button.cget("text"), "仕入・入荷")
        controls = home.selected_label.master.master
        self.assertFalse(controls.grid_columnconfigure(0)["uniform"])
        self.assertFalse(controls.grid_columnconfigure(1)["uniform"])
        heights = []
        for size in ("960x600", "940x560", "1280x800"):
            with self.subTest(size=size):
                home.geometry(size)
                self.pump()
                heights.append(home.tree.winfo_height())
                self.assert_home_widgets_fit(home)
                self.assertLessEqual(home.procurement_button.winfo_rootx() + home.procurement_button.winfo_width(),
                                     home.adjust_button.winfo_rootx())
                entries = {str(entry.cget("textvariable")): entry for entry in home.half_width_entries}
                name = next(widget for widget in self.home_widgets(home)
                            if widget.winfo_class() == "TEntry" and
                            str(widget.cget("textvariable")) == str(home.name_var))
                self.assertEqual(name.winfo_rooty(), home.code_entry.winfo_rooty())
                self.assertGreaterEqual(name.winfo_width(), 150)
                self.assertEqual(entries[str(home.case_size_var)].winfo_rooty(),
                                 entries[str(home.reorder_point_var)].winfo_rooty())
        self.assertGreater(heights[2], heights[0])
        self.assertGreaterEqual(heights[1], 6 * 20)

    def home_widgets(self, parent):
        for child in parent.winfo_children():
            yield child
            yield from self.home_widgets(child)

    def assert_home_widgets_fit(self, home):
        for widget in self.home_widgets(home):
            if widget.winfo_viewable():
                parent = widget.master
                with self.subTest(widget=str(widget)):
                    self.assertGreaterEqual(widget.winfo_rootx(), parent.winfo_rootx())
                    self.assertGreaterEqual(widget.winfo_rooty(), parent.winfo_rooty())
                    self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                         parent.winfo_rootx() + parent.winfo_width())
                    self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(),
                                         parent.winfo_rooty() + parent.winfo_height())
                    if widget.winfo_class() in ("TButton", "TEntry"):
                        self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth())

    def test_home_v2_omits_legacy_receipt_widgets_variables_and_references(self):
        home = self.home_window()
        for name in ("receive_cases_entry", "receive_units_entry", "receive_button",
                     "receive_cases_var", "receive_units_var"):
            self.assertFalse(hasattr(home, name), name)
        texts = [str(widget.cget("text")) for widget in self.home_widgets(home)
                 if widget.winfo_class() in ("TLabel", "TButton")]
        for text in ("入荷", "入荷する", "入荷の空欄は0。合計1個以上で登録できます。"):
            self.assertNotIn(text, texts)
        self.assertFalse(any(widget.winfo_class() == "TSeparator" for widget in self.home_widgets(home)))
        self.assertEqual(home._movement_widgets,
                         (home.ship_quantity_entry, home.ship_button, home.adjust_button))
        self.assertEqual(tuple(str(entry.cget("textvariable")) for entry in home.half_width_entries),
                         tuple(str(variable) for variable in
                               (home.code_var, home.case_size_var, home.reorder_point_var, home.ship_quantity_var)))
        self.assertEqual(tuple(home.ime_input.entries), tuple(home.half_width_entries))
        before = self.database.read_bytes()
        with patch.object(home.store, "receive") as legacy_receive:
            home.receive_stock()
            home.new_product()
            home.receive_stock()
            legacy_receive.assert_not_called()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertTrue(all(widget.instate(["disabled"]) for widget in home._movement_widgets))
        self.assertFalse(home.procurement_button.instate(["disabled"]))
        home.tree.selection_set("A")
        self.pump()
        self.assertTrue(all(not widget.instate(["disabled"]) for widget in home._movement_widgets))
        home.ship_quantity_var.set("3")
        home.new_product()
        self.assertEqual(home.ship_quantity_var.get(), "")

    def test_home_v2_stock_backup_and_csv_locks_restore_available_controls(self):
        home = self.home_window()
        for selected in (True, False):
            if not selected:
                home.new_product()
            for operation in ("stock", "backup", "csv"):
                with self.subTest(selected=selected, operation=operation):
                    with patch.object(home, "backup_manager", Mock()):
                        if operation == "backup":
                            self.assertTrue(home._begin_backup())
                        else:
                            self.assertTrue(home.begin_stock_operation())
                            home._csv_active = operation == "csv"
                        self.assertTrue(home.procurement_button.instate(["disabled"]))
                        self.assertTrue(all(widget.instate(["disabled"]) for widget in home._movement_widgets))
                        self.assertIsNone(home.open_procurement())
                        self.assertFalse(home.begin_stock_operation())
                        if operation == "backup":
                            home._end_backup()
                        else:
                            home._csv_active = False
                            home.end_stock_operation()
                        self.assertFalse(home.procurement_button.instate(["disabled"]))
                        self.assertTrue(all(widget.instate(["disabled"]) == (not selected)
                                            for widget in home._movement_widgets))
                        self.assertTrue(all(not button.instate(["disabled"]) for button in
                                            (home.save_button, home.csv_import_button,
                                             home.csv_template_button, home.backup_button)))

    def test_home_v2_long_name_stock_and_status_wrap_at_minimum_size(self):
        home = self.home_window()
        home.store.update_product("A", "長い商品名" * 8, MAX_INTEGER, 0)
        home.store.adjust_stock("A", MAX_INTEGER, "OTHER")
        home.refresh_products(preferred_code="A")
        home.geometry("940x560")
        home.db_path = "C:\\" + "非常に長いフォルダ\\" * 35 + "explicit-v2.sqlite3"
        home.status_var.set("保存は完了しました。画面の更新に失敗したため、再読み込みしてください。" * 3)
        home.backup_status_var.set("最終成功：2026-11-12　バックアップの保存先を確認してください。" * 3)
        self.pump()
        self.assert_home_widgets_fit(home)
        self.assertGreater(home.selected_label.winfo_height(), 20)
        self.assertLessEqual(int(home.selected_label.cget("wraplength")), home.selected_label.winfo_width())
        self.assertIn("…", home.db_display_var.get())
        with patch("app.messagebox.showinfo") as show:
            home.db_label.event_generate("<Button-1>")
            self.pump()
            self.assertIn(home.db_path, show.call_args.args[1])
        self.assertEqual(home.stock_number_var.get(), str(MAX_INTEGER))
        self.assertEqual(home.case_number_var.get(), str(MAX_INTEGER))
        home.ship_quantity_var.set("1")
        with patch("app.messagebox.showinfo"):
            home.ship_button.invoke()
        self.assertEqual(home.store.get_product("A").stock, MAX_INTEGER - 1)
        self.assertEqual(home.ship_quantity_var.get(), "")

    def test_home_entry_enter_is_blocked_with_working_monitor_and_click_still_opens(self):
        home = self.home_window()
        button = home.procurement_button
        events = ("<Return>", "<KeyRelease-Return>")
        previous = {sequence: home.bind_all(sequence) for sequence in events}
        tags = button.bindtags()
        commands, escaped = [], []
        try:
            for sequence in events:
                commands.append(home.bind_all(sequence, lambda _event: escaped.append(True)))
            button.focus_force()
            self.pump()
            self.assertIs(home.focus_get(), button)
            button.bindtags(("all",))
            for sequence in events:
                escaped.clear()
                button.event_generate(sequence)
                self.pump()
                self.assertEqual(escaped, [True])
            button.bindtags(tags)
            escaped.clear()
            with patch("app.open_procurement_window", wraps=procurement_gui.open_procurement_window) as opening:
                for sequence in events:
                    button.event_generate(sequence)
                    self.pump()
                    opening.assert_not_called()
                    self.assertEqual(escaped, [])
                button.invoke()
                opening.assert_called_once_with(home, home.store.db_path, "A")
        finally:
            button.bindtags(tags)
            for sequence, script in previous.items():
                home.tk.call("bind", "all", sequence, script)
            for command in commands:
                home.deletecommand(command)

    def test_home_missing_saved_product_is_rejected_without_writes(self):
        home = self.home_window()
        before = self.database.read_bytes()
        children = set(home.winfo_children())
        self.assertIsNone(procurement_gui.open_procurement_window(home, home.store.db_path, "MISSING"))
        self.assertEqual(set(home.winfo_children()), children)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertIn("商品が見つかりません", self.error_text())

    def test_home_accepts_inventory_basename_only_at_its_explicit_disposable_path(self):
        path = self.directory / "inventory.sqlite3"
        schema.create_v2_database(path)
        home = self.home_window(path=path)
        with patch("schema._connect", wraps=schema._connect) as connect:
            window = home.open_procurement()
        self.assertIsNotNone(window)
        self.assertTrue(connect.call_args_list)
        self.assertTrue(all(Path(call.args[0]).resolve() == path.resolve() for call in connect.call_args_list))
        self.assertNotEqual(path.resolve(), (WORKSPACE / "inventory.sqlite3").resolve())

    def test_receipt_name_quantity_stock_movement_and_revision_zero_match_after_reopen(self):
        window = self.receipt_window()
        supplier = window.store.add_supplier("仕入雑貨")
        window.refresh_receipt_choices()
        window.receipt_supplier_combo.current(1)
        window.receipt_total_var.set("123")
        window.name_var.set("仕入先の登録用入力")
        versions = self.receipt_snapshot(window)["product_revisions"]
        with patch.object(window.receipt_store, "receive", wraps=window.receipt_store.receive) as receive:
            window.receipt_button.invoke()
            receive.assert_called_once_with("A", "1", "2", expected_case_size=6,
                                            supplier_id=supplier.id, purchase_total_yen=123)
        self.assertEqual(self.receipt_input(window), ("ノート", "", "", "", "未指定"))
        self.assertEqual(window.name_var.get(), "仕入先の登録用入力")
        self.assertEqual(window.status_var.get(), "ノートの入荷を登録しました。在庫：8個")
        self.assertEqual(self.rows(window), [(supplier.name, "有効")])
        snapshot = self.receipt_snapshot(window)
        window.close()
        with closing(ReceiptStore(self.database)) as reopened:
            self.assertEqual(reopened.get_product("A").stock, 8)
            movement = reopened._connection.execute("SELECT * FROM stock_movements").fetchone()
            self.assertEqual(tuple(movement[key] for key in (
                "product_code", "kind", "quantity_delta", "receive_cases", "receive_bottles",
                "case_size_at_receipt", "supplier", "purchase_total_yen")),
                ("A", "receipt", 8, 1, 2, 6, supplier.name, 123))
            revision = reopened._connection.execute("SELECT * FROM receipt_procurement_revisions").fetchone()
            self.assertEqual(tuple(revision[key] for key in (
                "receipt_movement_id", "revision_no", "supplier_id", "supplier_name_snapshot",
                "purchase_total_yen", "reason", "business_date", "recorded_at")),
                (movement["id"], 0, supplier.id, supplier.name, 123, None,
                 movement["business_date"], movement["recorded_at"]))
            self.assertEqual(reopened._connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(snapshot["product_revisions"], versions)
        self.showerror.assert_not_called()

    def test_receipt_optional_supplier_and_money_blank_zero_and_boundaries_are_independent(self):
        window = self.receipt_window()
        supplier = window.store.add_supplier("選択可能")
        window.refresh_receipt_choices()
        for index, (select, raw, amount) in enumerate((
            (False, "", None), (True, "", None), (False, "0", 0), (True, "0", 0),
            (False, "1", 1), (True, "9999999", 9_999_999), (False, " 00123 ", 123),
            (False, "0" * 5000, 0)), 1):
            with self.subTest(supplier=select, raw=raw[:20]):
                self.fill_receipt(window, cases="", units="1", total=raw)
                window.receipt_supplier_combo.current(1 if select else 0)
                window.receipt_button.invoke()
                connection = window.receipt_store._connection
                revision = connection.execute(
                    "SELECT supplier_id, supplier_name_snapshot, purchase_total_yen FROM receipt_procurement_revisions "
                    "ORDER BY receipt_movement_id DESC LIMIT 1").fetchone()
                self.assertEqual(tuple(revision), (supplier.id if select else None,
                                                  supplier.name if select else None, amount))
                self.assertEqual(window.receipt_store.get_product("A").stock, index)
        self.showerror.assert_not_called()

    def test_receipt_supplier_choices_keep_ids_through_management_and_exclude_inactive(self):
        window = self.receipt_window()
        supplier = window.store.add_supplier("名称")
        inactive = window.store.add_supplier("無効の名称")
        window.store.deactivate_supplier(inactive.id)
        with patch.object(window.store, "list_suppliers", wraps=window.store.list_suppliers) as listing:
            window.refresh_receipt_choices()
            listing.assert_called_once_with()
        self.assertEqual(window.receipt_supplier_combo.cget("values"), ("未指定", f"名称 [{supplier.id}]"))
        window.receipt_supplier_combo.current(1)
        window._refresh_suppliers()
        window.tree.selection_set(str(supplier.id))
        with patch("procurement_gui.simpledialog.askstring", return_value="変更名称"):
            window.rename_button.invoke()
        self.assertEqual(window.receipt_supplier_combo.get(), f"変更名称 [{supplier.id}]")
        window.tree.selection_set(str(supplier.id))
        with patch("procurement_gui.messagebox.askyesno", return_value=True):
            window.deactivate_button.invoke()
        self.assertEqual(window.receipt_supplier_combo.cget("values"), ("未指定",))
        self.assertEqual(window.receipt_supplier_combo.current(), -1)
        before = self.receipt_snapshot(window)
        window.receive_stock()
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertIn("未指定", self.error_text())
        window.tree.selection_set(str(supplier.id))
        window.reactivate_button.invoke()
        self.assertIn(f"変更名称 [{supplier.id}]", window.receipt_supplier_combo.cget("values"))
        window.receipt_supplier_combo.current(1)
        window.receive_stock()
        revision = window.receipt_store._connection.execute(
            "SELECT supplier_id, supplier_name_snapshot FROM receipt_procurement_revisions").fetchone()
        self.assertEqual(tuple(revision), (supplier.id, "変更名称"))

    def test_receipt_initial_and_explicit_unspecified_survive_refresh_and_save(self):
        window = self.receipt_window()
        combo = window.receipt_supplier_combo
        self.assertEqual((combo.current(), combo.get()), (0, "未指定"))
        window.name_var.set("仕入先A")
        window.save_button.invoke()
        self.assertEqual((combo.current(), combo.get()), (0, "未指定"))
        combo.current(1)
        combo.current(0)
        before = self.receipt_snapshot(window)
        for _ in range(3):
            window.refresh_receipt_choices()
            window._refresh_suppliers()
            self.assertEqual((combo.current(), combo.get()), (0, "未指定"))
        self.assertEqual(self.receipt_snapshot(window), before)
        window.receipt_button.invoke()
        self.assertEqual(window.receipt_store.get_product("A").stock, 8)
        self.assertEqual([tuple(row) for row in window.receipt_store._connection.execute(
            "SELECT supplier_id, supplier_name_snapshot FROM receipt_procurement_revisions")], [(None, None)])
        self.showerror.assert_not_called()

    def test_receipt_valid_supplier_keeps_id_after_reordering_and_refresh(self):
        window = self.receipt_window()
        window.name_var.set("仕入先B")
        window.save_button.invoke()
        supplier = window.store.list_suppliers()[0]
        combo = window.receipt_supplier_combo
        combo.current(1)
        window.name_var.set("仕入先A")
        window.save_button.invoke()
        self.assertEqual(combo.current(), 2)
        for _ in range(3):
            window.refresh_receipt_choices()
            window._refresh_suppliers()
            self.assertEqual(window._receipt_suppliers[combo.current()].id, supplier.id)
            self.assertEqual(combo.get(), f"{supplier.name} [{supplier.id}]")
        window.receipt_button.invoke()
        self.assertEqual(window.receipt_store.get_product("A").stock, 8)
        self.assertEqual([tuple(row) for row in window.receipt_store._connection.execute(
            "SELECT supplier_id, supplier_name_snapshot FROM receipt_procurement_revisions")],
            [(supplier.id, supplier.name)])
        self.showerror.assert_not_called()

    def test_receipt_expired_supplier_stays_blank_until_explicit_unspecified_selection(self):
        window = self.receipt_window()
        window.name_var.set("仕入先A")
        window.save_button.invoke()
        supplier = window.store.list_suppliers()[0]
        combo = window.receipt_supplier_combo
        combo.current(1)
        window.tree.selection_set(str(supplier.id))
        with patch("procurement_gui.messagebox.askyesno", return_value=True):
            window.deactivate_button.invoke()
        self.assertEqual((combo.current(), combo.get()), (-1, ""))
        before = self.receipt_snapshot(window)
        inputs = self.receipt_input(window)
        for _ in range(3):
            for refresh in (window.refresh_receipt_choices, window._refresh_suppliers):
                refresh()
                self.assertEqual((combo.current(), combo.get()), (-1, ""))
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.receipt_input(window), inputs)
        window.name_var.set("仕入先B")
        window.save_button.invoke()
        self.assertEqual((combo.current(), combo.get()), (-1, ""))
        self.assertEqual(len(window.store.list_suppliers(include_inactive=True)), 2)
        before = self.receipt_snapshot(window)
        with patch.object(window.receipt_store, "receive", wraps=window.receipt_store.receive) as receive:
            window.receipt_button.invoke()
            receive.assert_not_called()
        self.showerror.assert_called_once()
        self.assertIn("有効な仕入先か「未指定」を選択", self.error_text())
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.receipt_input(window), inputs)
        combo.current(0)
        window.refresh_receipt_choices()
        with patch.object(window.receipt_store, "receive", wraps=window.receipt_store.receive) as receive:
            window.receipt_button.invoke()
            receive.assert_called_once_with("A", "1", "2", expected_case_size=6,
                                            supplier_id=None, purchase_total_yen=None)
        self.assertEqual(window.receipt_store.get_product("A").stock, 8)
        self.assertEqual(len(self.receipt_snapshot(window)["stock_movements"]), 1)
        self.assertEqual([tuple(row) for row in window.receipt_store._connection.execute(
            "SELECT supplier_id, supplier_name_snapshot FROM receipt_procurement_revisions")], [(None, None)])

    def test_receipt_expired_supplier_requires_explicit_reselection_after_reactivation(self):
        window = self.receipt_window()
        window.name_var.set("仕入先A")
        window.save_button.invoke()
        supplier = window.store.list_suppliers()[0]
        combo = window.receipt_supplier_combo
        combo.current(1)
        window.tree.selection_set(str(supplier.id))
        with patch("procurement_gui.messagebox.askyesno", return_value=True):
            window.deactivate_button.invoke()
        window.refresh_receipt_choices()
        self.assertEqual((combo.current(), combo.get()), (-1, ""))
        window.tree.selection_set(str(supplier.id))
        window.reactivate_button.invoke()
        self.assertTrue(window.store.list_suppliers()[0].is_active)
        self.assertEqual((combo.current(), combo.get()), (-1, ""))
        combo.current(next(i for i, item in enumerate(window._receipt_suppliers)
                           if item is not None and item.id == supplier.id))
        window.refresh_receipt_choices()
        self.assertEqual(window._receipt_suppliers[combo.current()].id, supplier.id)
        with patch.object(window.receipt_store, "receive", wraps=window.receipt_store.receive) as receive:
            window.receipt_button.invoke()
            receive.assert_called_once_with("A", "1", "2", expected_case_size=6,
                                            supplier_id=supplier.id, purchase_total_yen=None)
        self.assertEqual(window.receipt_store.get_product("A").stock, 8)
        self.assertEqual(len(self.receipt_snapshot(window)["stock_movements"]), 1)
        self.assertEqual([tuple(row) for row in window.receipt_store._connection.execute(
            "SELECT supplier_id, supplier_name_snapshot FROM receipt_procurement_revisions")],
            [(supplier.id, supplier.name)])
        self.showerror.assert_not_called()

    def test_receipt_inactive_and_missing_supplier_are_rechecked_by_api_without_partial_save(self):
        window = self.receipt_window()
        supplier = window.store.add_supplier("選択後に無効化")
        window.refresh_receipt_choices()
        window.receipt_supplier_combo.current(1)
        window.store.deactivate_supplier(supplier.id)
        for candidate in (supplier, Supplier(999, "不存在", True)):
            with self.subTest(supplier=candidate.id):
                window._set_receipt_suppliers([candidate])
                window.receipt_supplier_combo.current(1)
                before = self.receipt_snapshot(window)
                inputs = self.receipt_input(window)
                with patch.object(window.receipt_store, "receive", wraps=window.receipt_store.receive) as receive:
                    window.receive_stock()
                    receive.assert_called_once_with("A", "1", "2", expected_case_size=6,
                                                    supplier_id=candidate.id, purchase_total_yen=None)
                self.assertIn("有効な仕入先", self.error_text())
                self.assertEqual(self.receipt_snapshot(window), before)
                self.assertEqual(self.receipt_input(window), inputs)
                self.assertFalse(window._blocked)

    def test_receipt_invalid_quantity_money_and_unknown_product_preserve_all_data_and_input(self):
        window = self.receipt_window()
        cases = [dict(cases=value) for value in ("-1", "1.5", "文字", "１", "+1", str(MAX_INTEGER + 1))]
        cases += [dict(cases="", units=value) for value in ("", "0", "-1", "1.5", "文字")]
        cases += [dict(total=value) for value in (
            "-1", "10000000", "1.0", "文字", "1_000", "+1", "１", "9" * 5000)]
        for fields in cases:
            with self.subTest(fields=str(fields)[:80]):
                self.fill_receipt(window, **fields)
                before = self.receipt_snapshot(window)
                before_bytes = self.database.read_bytes()
                inputs = self.receipt_input(window)
                self.showerror.reset_mock()
                window.receipt_button.invoke()
                self.showerror.assert_called_once()
                self.assertEqual(self.showerror.call_args.args[0], "入荷登録エラー")
                self.assertEqual(self.receipt_input(window), inputs)
                self.assertEqual(self.receipt_snapshot(window), before)
                self.assertEqual(self.database.read_bytes(), before_bytes)
                self.assertNotIn("登録しました", window.status_var.get())
                self.assertFalse(window._blocked)
        self.fill_receipt(window)
        window.receive_stock()
        self.assertEqual(window.receipt_store.get_product("A").stock, 8)

    def test_receipt_duplicate_product_names_use_only_the_supplied_master_code(self):
        window = self.receipt_window()
        with window.store._connection:
            window.store._connection.execute("INSERT INTO products VALUES ('B', 'ノート', 12, 0, 0)")
            window.store._connection.execute("""
                INSERT INTO product_revisions
                    (product_code, operation, business_date, recorded_at, name, case_size, reorder_point)
                VALUES ('B', 'create', '2026-11-12', '2026-11-12T00:00:00Z', 'ノート', 12, 0)
            """)
        window.refresh_receipt_choices()
        window.receive_stock()
        self.assertEqual(window.receipt_store.get_product("A").stock, 8)
        self.assertEqual(window.receipt_store.get_product("B").stock, 0)
        window.close()
        window = self.open_window("B")
        self.fill_receipt(window)
        self.assertEqual((window.receipt_code_var.get(), window.receipt_product_var.get(),
                          window.receipt_case_size_var.get()), ("B", "ノート", "12"))
        window.receive_stock()
        self.assertEqual(window.receipt_store.get_product("A").stock, 8)
        self.assertEqual(window.receipt_store.get_product("B").stock, 14)

    def test_receipt_stock_limit_is_enforced_by_api(self):
        window = self.receipt_window()
        window.receipt_store.receive("A", bottles=MAX_INTEGER)
        before = self.receipt_snapshot(window)
        window.receive_stock()
        self.assertIn("大きすぎ", self.error_text())
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.receipt_input(window), ("ノート", "1", "2", "", "未指定"))

    def test_receipt_write_and_commit_failures_reach_injection_and_roll_back_every_table(self):
        window = self.receipt_window()
        connection = window.receipt_store._connection
        for action, argument in ((sqlite3.SQLITE_UPDATE, "products"),
                                 (sqlite3.SQLITE_INSERT, "stock_movements"),
                                 (sqlite3.SQLITE_INSERT, "receipt_procurement_revisions"),
                                 (sqlite3.SQLITE_TRANSACTION, "COMMIT")):
            with self.subTest(failure=argument):
                before = self.receipt_snapshot(window)
                before_bytes = self.database.read_bytes()
                inputs = self.receipt_input(window)
                denied = []

                def reject(actual_action, actual_argument, *unused):
                    if (actual_action, actual_argument) == (action, argument):
                        denied.append(argument)
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                connection.set_authorizer(reject)
                try:
                    window.receive_stock()
                finally:
                    connection.set_authorizer(None)
                self.assertEqual(denied, [argument])
                self.assertEqual(self.receipt_snapshot(window), before)
                self.assertEqual(self.database.read_bytes(), before_bytes)
                self.assertEqual(self.receipt_input(window), inputs)
                self.assertFalse(connection.in_transaction)
                self.assertIn("保存結果を確認できません", self.error_text())
                self.assertTrue(window._blocked)
                with patch.object(window.receipt_store, "receive") as receive:
                    window.receive_stock()
                    receive.assert_not_called()
                window.close()
                window = self.open_window("A")
                self.fill_receipt(window)
                connection = window.receipt_store._connection

    def test_receipt_busy_and_pre_save_read_failure_allow_retry_and_preserve_inputs(self):
        window = self.receipt_window()
        inputs = self.receipt_input(window)
        before = self.receipt_snapshot(window)
        with patch.object(window.store, "list_suppliers", side_effect=OSError("read failed")) as listing, \
                patch.object(window.receipt_store, "receive") as receive:
            window.refresh_receipt_choices()
            listing.assert_called_once_with()
            receive.assert_not_called()
        self.assertFalse(window._blocked)
        with patch.object(window.receipt_store, "receive",
                          side_effect=schema.DatabaseBusyError(schema.DB_BUSY_MESSAGE)) as receive:
            window.receive_stock()
            receive.assert_called_once()
        self.assertIn(schema.DB_BUSY_MESSAGE, self.error_text())
        self.assertEqual(self.receipt_input(window), inputs)
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertFalse(window._blocked)
        window.receive_stock()
        self.assertEqual(window.receipt_store.get_product("A").stock, 8)

    def test_receipt_reentry_repeated_invoke_and_mouse_double_click_do_not_duplicate(self):
        self.root.deiconify()
        window = self.receipt_window()
        original = window.receipt_store.receive

        def reenter(*args, **kwargs):
            for control in (window.save_button, window.rename_button, window.deactivate_button,
                            window.reactivate_button, window.receipt_button, window.close_button):
                self.assertTrue(control.instate(["disabled"]))
            window.receive_stock()
            window.add_supplier()
            window.change_supplier("rename")
            window.refresh_receipt_choices()
            window.close()
            return original(*args, **kwargs)

        with patch.object(window.receipt_store, "receive", side_effect=reenter) as receive, \
                patch.object(window.store, "add_supplier") as add:
            button = window.receipt_button
            for _ in range(2):
                button.event_generate("<ButtonPress-1>", x=4, y=4)
                button.event_generate("<ButtonRelease-1>", x=4, y=4)
                self.pump()
            window.receipt_button.invoke()
            receive.assert_called_once_with("A", "1", "2", expected_case_size=6,
                                            supplier_id=None, purchase_total_yen=None)
            add.assert_not_called()
        self.assertEqual(window.receipt_store.get_product("A").stock, 8)
        self.assertEqual(len(self.receipt_snapshot(window)["stock_movements"]), 1)

    def test_receipt_saved_response_loss_never_replays_and_reopening_shows_one_receipt(self):
        window = self.receipt_window()
        original = window.receipt_store.receive
        inputs = self.receipt_input(window)

        def lost_response(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("lost response after commit")

        with patch.object(window.receipt_store, "receive", side_effect=lost_response) as receive:
            window.receive_stock()
            window.receive_stock()
            self.assertEqual(receive.call_count, 1)
        self.assertEqual(self.receipt_input(window), inputs)
        self.assertIn("再登録せず", self.error_text())
        self.assertTrue(window.receipt_button.instate(["disabled"]))
        window.close()
        reopened = self.open_window()
        self.assertEqual(reopened.receipt_store.get_product("A").stock, 8)
        self.assertEqual(len(self.receipt_snapshot(reopened)["receipt_procurement_revisions"]), 1)

    def test_receipt_post_commit_clear_or_refresh_failure_blocks_every_write_without_replay(self):
        self.receipt_window().close()
        for attribute in ("set", "_refresh_suppliers", "_load_receipt_product"):
            window = self.open_window("A")
            self.fill_receipt(window)
            target = window.receipt_cases_var if attribute == "set" else window
            error = tk.TclError("clear failed") if attribute == "set" else OSError("refresh failed")
            before_stock = window.receipt_store.get_product("A").stock
            with self.subTest(failure=attribute), patch.object(target, attribute, side_effect=error) as failing, \
                    patch.object(window.receipt_store, "receive", wraps=window.receipt_store.receive) as receive:
                window.receive_stock()
                failing.assert_called_once()
                self.assertIn("入荷登録は完了しましたが", self.error_text())
                self.assertTrue(window._blocked)
                window.receive_stock()
                window.add_supplier()
                window.change_supplier("rename")
                self.assertEqual(receive.call_count, 1)
                self.assertFalse(window.close_button.instate(["disabled"]))
                self.assertEqual(window.receipt_store.get_product("A").stock, before_stock + 8)
            window.close()

    def test_receipt_numeric_ime_restores_for_japanese_product_and_on_window_close(self):
        self.root.deiconify()
        window = self.receipt_window()
        backend = FakeIme()
        window.ime_input.backend = backend
        callbacks = []
        self.root.report_callback_exception = lambda *args: callbacks.append(args)
        for entry in (window.receipt_cases_entry, window.receipt_units_entry, window.receipt_total_entry):
            entry.focus_force()
            self.pump()
            window.ime_input.sync()
            self.assertFalse(backend.opened)
        window.name_entry.focus_force()
        self.pump()
        self.assertTrue(backend.opened)
        self.assertNotIn(window.name_entry, window.ime_input.entries)
        window.name_var.set("日本語の仕入先名")
        self.assertEqual(window.name_var.get(), "日本語の仕入先名")
        window.receipt_cases_entry.focus_force()
        self.pump()
        self.assertFalse(backend.opened)
        controller = window.ime_input
        window.close()
        self.assertTrue(backend.opened)
        self.assertTrue(controller.closed)
        self.assertIsNone(controller.pending)
        self.assertEqual(callbacks, [])
        self.showerror.assert_not_called()

    def test_receipt_shared_ime_controller_is_reused_and_not_closed_with_child(self):
        controller = HalfWidthInput(self.root, (), lambda message: self.fail(message), backend=FakeIme())
        self.addCleanup(controller.close)
        self.root.ime_input = controller
        window = self.receipt_window()
        self.assertIs(window.ime_input, controller)
        self.assertIn(window.receipt_total_entry, controller.entries)
        self.assertNotIn(window.name_entry, controller.entries)
        self.assertNotIn(window.receipt_product_label, controller.entries)
        window.close()
        self.assertFalse(controller.closed)
        self.assertEqual(controller.entries, ())

    def test_owned_ime_restore_failure_on_all_exit_paths_never_updates_destroyed_status(self):
        self.root.deiconify()
        self.assertFalse(hasattr(self.root, "ime_input"))
        callbacks = []
        self.root.report_callback_exception = lambda kind, error, _tb: callbacks.append((kind, str(error)))
        for exit_method in ("button", "native", "parent"):
            with self.subTest(exit=exit_method):
                callbacks.clear()
                window = self.receipt_window() if exit_method == "button" else self.open_window("A")
                self.assertTrue(window._owns_ime)
                self.assertIs(window.ime_input.root, window)
                self.assertTrue(window.load_history())
                stores = (window.store, window.receipt_store, window.history_reader, window.procurement_reader)
                controller = window.ime_input
                backend = controller.backend = FakeIme()
                window.receipt_cases_entry.focus_force()
                self.pump()
                controller.sync()
                self.assertIsNotNone(controller.saved)
                self.assertFalse(backend.opened)
                saved = controller.saved
                updates = []
                configure = window.db_label.configure

                def record_update(*args, **kwargs):
                    updates.append((window._closed, bool(window.db_label.winfo_exists())))
                    return configure(*args, **kwargs)

                backend.fail = True
                with patch.object(window.db_label, "configure", side_effect=record_update), \
                        patch.object(stores[0], "close", wraps=stores[0].close) as supplier_close, \
                        patch.object(stores[1], "close", wraps=stores[1].close) as receipt_close, \
                        patch.object(stores[2], "close", wraps=stores[2].close) as history_close, \
                        patch.object(stores[3], "close", wraps=stores[3].close) as procurement_close:
                    if exit_method == "button":
                        window.close_button.invoke()
                    elif exit_method == "native":
                        self.root.tk.call("destroy", window._w)
                    else:
                        self.close_root()
                    exit_callbacks = tuple(callbacks)
                    window.close()
                    window.destroy()
                    window.status_var.set("終了後のIME通知")
                    window.history_status_var.set("終了後の履歴通知")
                    for close in (supplier_close, receipt_close, history_close, procurement_close):
                        close.assert_called_once_with()
                self.assertTrue(window._closed)
                self.assertTrue(controller.closed)
                self.assertIsNone(controller.pending)
                self.assertIsNone(controller.saved)
                self.assertEqual(controller.last_restore_failure.state, saved)
                self.assertIn((saved.hwnd, True), backend.changes)
                for store in stores:
                    with self.assertRaises(sqlite3.ProgrammingError):
                        store._connection.execute("SELECT 1")
                self.assertEqual(exit_callbacks, ())
                self.assertEqual(callbacks, [])
                self.assertTrue(all(not closed and exists for closed, exists in updates), updates)
        self.showerror.assert_not_called()

    def test_status_traces_skip_closed_window_and_missing_label(self):
        window = self.open_window()
        callbacks = []
        self.root.report_callback_exception = lambda kind, error, _tb: callbacks.append((kind, str(error)))
        original = window.db_label.cget("text")
        with patch.object(window.db_label, "configure", wraps=window.db_label.configure) as configure:
            for state in ("closed", "missing_label"):
                with self.subTest(state=state):
                    callbacks.clear()
                    configure.reset_mock()
                    if state == "missing_label":
                        window.db_label.destroy()
                    else:
                        window._closed = True
                    try:
                        for variable in (window.status_var, window.history_status_var):
                            variable.set("終了中・表示先破棄後の通知")
                        self.assertEqual(callbacks, [])
                        configure.assert_not_called()
                        if state == "closed":
                            self.assertEqual(window.db_label.cget("text"), original)
                    finally:
                        window._closed = False

    def test_owned_ime_restore_error_remains_visible_while_window_is_open_and_can_recover(self):
        self.root.deiconify()
        window = self.receipt_window()
        controller = window.ime_input
        backend = controller.backend = FakeIme()
        callbacks = []
        self.root.report_callback_exception = lambda kind, error, _tb: callbacks.append((kind, str(error)))
        window.receipt_cases_entry.focus_force()
        self.pump()
        self.assertIsNotNone(controller.saved)
        backend.fail = True
        window.name_entry.focus_force()
        self.pump()
        self.assertFalse(window._closed)
        self.assertIn("IMEの状態復元：injected", window.status_var.get())
        self.assertIn(window.status_var.get(), window.db_label.cget("text"))
        self.assertIsNotNone(controller.saved)
        backend.fail = False
        controller.restore()
        self.assertTrue(backend.opened)
        self.assertIsNone(controller.saved)
        window.close()
        self.assertTrue(controller.closed)
        self.assertEqual(callbacks, [])

    def test_shared_ime_restore_failure_notifies_live_parent_and_keeps_controller_usable(self):
        self.root.deiconify()
        notice = tk.StringVar(self.root)
        label = ttk.Label(self.root, textvariable=notice)
        label.pack()
        entry = ttk.Entry(self.root)
        entry.pack()
        backend = FakeIme()
        controller = HalfWidthInput(self.root, (entry,), notice.set, backend=backend)
        self.addCleanup(controller.close)
        self.root.ime_input = controller
        callbacks = []
        self.root.report_callback_exception = lambda kind, error, _tb: callbacks.append((kind, str(error)))
        window = self.receipt_window()
        self.assertFalse(window._owns_ime)
        self.assertIs(window.ime_input, controller)
        window.receipt_cases_entry.focus_force()
        self.pump()
        # 故障注入の前提をFocusInの配送時期に依存させず、通常の制御経路で作る。
        self.assertIs(self.root.focus_get(), window.receipt_cases_entry)
        controller.sync()
        self.assertIsNotNone(controller.saved)
        self.assertFalse(backend.opened)
        saved = controller.saved
        self.assertEqual(saved.hwnd, window.winfo_id())
        backend.fail = True
        window.close()
        self.assertIn("IMEの状態復元は未確認", label.cget("text"))
        self.assertIsNotNone(controller.last_restore_failure)
        self.assertEqual(controller.last_restore_failure.state, saved)
        self.assertIn((saved.hwnd, True), backend.changes)
        self.assertEqual(label.cget("text"), notice.get())
        self.assertIsNone(controller.saved)
        self.assertFalse(controller.closed)
        self.assertEqual(controller.entries, (entry,))
        backend.fail = False
        backend.opened = True  # 復元未確認後に、ユーザーが親画面で日本語入力へ戻す。
        entry.focus_force()
        self.pump()
        controller.sync()
        self.assertFalse(backend.opened)
        self.assertIsNotNone(controller.saved)
        self.assertEqual(controller.saved.hwnd, self.root.winfo_id())
        controller.restore()
        self.assertTrue(backend.opened)
        self.assertIsNone(controller.saved)
        self.assertEqual(callbacks, [])

    def test_receipt_combobox_popdowns_refresh_choices_and_enter_selects_without_saving(self):
        self.root.deiconify()
        window = self.receipt_window()
        supplier = window.store.add_supplier("新しく登録した仕入先")
        inactive = window.store.add_supplier("無効の仕入先")
        window.store.deactivate_supplier(inactive.id)
        window.ime_input.backend = FakeIme()
        callbacks = []
        self.root.report_callback_exception = lambda *args: callbacks.append(args)
        with patch.object(window.receipt_store, "receive") as receive:
            for combo, expected in ((window.receipt_supplier_combo, f"{supplier.name} [{supplier.id}]"),):
                combo.focus_force()
                self.pump()
                combo.event_generate("<ButtonPress-1>", x=combo.winfo_width() - 5, y=8)
                combo.event_generate("<ButtonRelease-1>", x=combo.winfo_width() - 5, y=8)
                self.pump()
                popdown = str(combo.tk.call("ttk::combobox::PopdownWindow", str(combo)))
                self.assertTrue(int(combo.tk.call("winfo", "ismapped", popdown)))
                self.assertEqual(str(combo.tk.call("focus")), popdown + ".f.l")
                for _ in combo.cget("values"):
                    combo.tk.call("event", "generate", popdown + ".f.l", "<KeyPress-Down>")
                combo.tk.call("event", "generate", popdown + ".f.l", "<KeyPress-Return>")
                self.pump()
                self.assertFalse(int(combo.tk.call("winfo", "ismapped", popdown)))
                self.assertEqual(combo.get(), expected)
                self.assertTrue(window.ime_input.backend.opened)
            receive.assert_not_called()
        self.assertEqual(callbacks, [])
        self.assertEqual(window.receipt_supplier_combo.cget("values"),
                         ("未指定", f"{supplier.name} [{supplier.id}]"))
        self.assertEqual(self.receipt_snapshot(window)["stock_movements"], [])
        self.showerror.assert_not_called()

    def test_receipt_connections_close_once_on_all_exit_paths_and_ignore_late_actions(self):
        for exit_method in ("button", "native", "parent"):
            with self.subTest(exit=exit_method):
                window = self.open_window()
                with patch.object(window.store, "close", wraps=window.store.close) as suppliers, \
                        patch.object(window.receipt_store, "close", wraps=window.receipt_store.close) as receipts:
                    if exit_method == "button":
                        window.close_button.invoke()
                    elif exit_method == "native":
                        self.root.tk.call("destroy", window._w)
                    else:
                        self.close_root()
                    window.close()
                    window.destroy()
                    window.receive_stock()
                    window.refresh_receipt_choices()
                    suppliers.assert_called_once_with()
                    receipts.assert_called_once_with()
                for store in (window.store, window.receipt_store):
                    with self.assertRaises(sqlite3.ProgrammingError):
                        store._connection.execute("SELECT 1")

    def test_receipt_initialization_failure_closes_both_connections_and_partial_window(self):
        children = set(self.root.winfo_children())
        supplier_store = SupplierStore(self.database)
        with patch("procurement_gui.SupplierStore", return_value=supplier_store), \
                patch("procurement_gui.ReceiptStore", side_effect=OSError("open failed")), \
                patch.object(supplier_store, "close", wraps=supplier_store.close) as close:
            self.assertIsNone(procurement_gui.open_procurement_window(self.root, self.database))
            close.assert_called_once_with()
        supplier_store = SupplierStore(self.database)
        receipt_store = ReceiptStore(self.database)
        with patch("procurement_gui.SupplierStore", return_value=supplier_store), \
                patch("procurement_gui.ReceiptStore", return_value=receipt_store), \
                patch.object(receipt_store, "get_product", side_effect=sqlite3.OperationalError("read failed")), \
                patch.object(supplier_store, "close", wraps=supplier_store.close) as suppliers, \
                patch.object(receipt_store, "close", wraps=receipt_store.close) as receipts:
            self.assertIsNone(procurement_gui.open_procurement_window(self.root, self.database, "A"))
            suppliers.assert_called_once_with()
            receipts.assert_called_once_with()
        self.assertEqual(set(self.root.winfo_children()), children)
        for store in (supplier_store, receipt_store):
            with self.assertRaises(sqlite3.ProgrammingError):
                store._connection.execute("SELECT 1")

    def test_receipt_preserves_existing_layout_labels_and_uses_no_extra_toplevel(self):
        window = self.open_window()
        for control, row, column, span, text in (
            (window.tree, 1, 0, 3, None), (window.name_entry, 2, 1, 1, None),
            (window.save_button, 2, 2, 1, "登録"), (window.close_button, 2, 4, 1, "閉じる")):
            grid = control.grid_info()
            self.assertEqual((grid["row"], grid["column"], grid["columnspan"]), (row, column, span))
            if text:
                self.assertEqual(control.cget("text"), text)
        self.assertEqual([button.cget("text") for button in (
            window.rename_button, window.deactivate_button, window.reactivate_button)],
            ["名称変更", "無効化", "再有効化"])
        self.assertEqual(window.tabs.grid_info()["row"], 3)
        self.assertEqual(window.tabs.grid_info()["columnspan"], 5)
        self.assertEqual(window.tabs.tabs(), (str(window.receipt_frame), str(window.history_frame)))
        self.assertEqual([window.tabs.tab(tab, "text") for tab in window.tabs.tabs()], ["入荷登録", "仕入履歴"])
        self.assertEqual(window.receipt_frame.winfo_manager(), "notebook")
        self.assertIs(window.receipt_cases_entry.master, window.receipt_frame)
        self.assertEqual(self.root.winfo_children(), [window])
        self.assertFalse(any(isinstance(child, tk.Toplevel) for child in window.winfo_children()))
        self.assertLessEqual(window.winfo_reqheight(), window.winfo_screenheight())

    def test_receipt_rejects_separate_home_database_before_connecting(self):
        with closing(InventoryStore(self.directory / "separate-home-v1.sqlite3")) as home:
            home.add_product("A", "ホーム商品", 12, 0)
            home.receive("A", bottles=3)
            before = home.db_path.read_bytes()
            self.root.store = home
            own_before = self.database.read_bytes()
            with patch("procurement_gui.SupplierStore") as suppliers, \
                    patch("procurement_gui.ReceiptStore") as receipts:
                self.assertIsNone(procurement_gui.open_procurement_window(self.root, self.database))
                suppliers.assert_not_called()
                receipts.assert_not_called()
            self.assertIn("ホームと同じDB", self.error_text())
            self.assertEqual(self.database.read_bytes(), own_before)
            self.assertEqual(home.get_product("A").stock, 3)
            self.assertEqual(home.db_path.read_bytes(), before)

    def test_separate_v1_business_state_is_not_changed(self):
        with closing(InventoryStore(self.directory / "business-v1.sqlite3")) as v1:
            v1.add_product("A", "既存商品", 6, 2)
            v1.receive("A", 1, 2)
            v1.ship("A", 1)
            before = v1.db_path.read_bytes()
            window = self.open_window()
            window.name_var.set("v2だけに登録")
            window.add_supplier()
            self.assertEqual(v1.db_path.read_bytes(), before)
            self.assertEqual(v1.get_product("A").stock, 7)
            self.assertEqual(len(v1.list_stock_history().items), 2)

    def history_fixture(self):
        store = InventoryStore(self.database)
        self.addCleanup(store.close)
        store.add_product("A", "当時のノート", 6, 0)
        store.add_product("B", "赤ペン", 12, 0)
        receipts = ReceiptStore(self.database)
        self.addCleanup(receipts.close)
        return store, receipts

    def show_history(self, window):
        window.tabs.select(window.history_frame)
        self.pump()
        self.assertEqual(window.tabs.select(), str(window.history_frame))

    def history_rows(self, window):
        return [window.history_tree.item(item, "values") for item in window.history_tree.get_children()]

    def test_history_is_lazy_and_empty_success_is_distinct_from_failure(self):
        with patch("procurement_gui.HistoryReader", wraps=procurement_gui.HistoryReader) as history, \
                patch("procurement_gui.ReceiptProcurementReader", wraps=procurement_gui.ReceiptProcurementReader) as procurement:
            window = self.open_window()
            history.assert_not_called()
            procurement.assert_not_called()
            self.assertTrue(window.history_previous_button.instate(["disabled"]))
            self.assertTrue(window.history_next_button.instate(["disabled"]))
            self.show_history(window)
            history.assert_called_once_with(self.database.resolve())
            procurement.assert_called_once_with(self.database.resolve())
        self.assertEqual(self.history_rows(window), [])
        self.assertEqual(window.history_status_var.get(), "履歴がありません。")
        self.assertEqual(window.history_page_var.get(), "1ページ ／ 表示 0件（1ページ50件）")
        self.assertFalse(window.history_refresh_button.instate(["disabled"]))
        self.showerror.assert_not_called()

    def test_history_tab_switch_preserves_receipt_and_supplier_drafts_without_saving(self):
        window = self.receipt_window()
        supplier = window.store.add_supplier("選択中の仕入先")
        window.refresh_receipt_choices()
        window.receipt_supplier_combo.current(1)
        self.fill_receipt(window, cases="3", units="4", total="00500")
        window.name_var.set("登録前の仕入先名")
        draft, before = self.receipt_input(window), self.receipt_snapshot(window)
        with patch.object(window.receipt_store, "receive") as receive, \
                patch.object(window.store, "add_supplier") as add, \
                patch.object(window.store, "rename_supplier") as rename, \
                patch.object(window.store, "deactivate_supplier") as deactivate, \
                patch.object(window.store, "reactivate_supplier") as reactivate:
            for _ in range(2):
                self.show_history(window)
                window.history_refresh_button.invoke()
                window.tabs.select(window.receipt_frame)
                self.pump()
            for saving in (receive, add, rename, deactivate, reactivate):
                saving.assert_not_called()
        self.assertEqual(self.receipt_input(window), draft)
        self.assertEqual(window.name_var.get(), "登録前の仕入先名")
        self.assertEqual(window._receipt_suppliers[window.receipt_supplier_combo.current()].id, supplier.id)
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertFalse(window._receipt_saved)

    def test_history_shows_all_products_historical_names_quantities_latest_procurement_and_cancellation(self):
        store, receipts = self.history_fixture()
        with closing(SupplierStore(self.database)) as suppliers:
            original = suppliers.add_supplier("元の仕入先")
            corrected = suppliers.add_supplier("訂正時の仕入先")
            with patch("schema.current_timestamps", return_value=("2026-11-12", "2026-11-11T15:01:02Z")):
                receipts.receive("A", 1, 2, supplier_id=original.id, purchase_total_yen=100)
            first = store.list_stock_history(kind="receipt").items[0].id
            store.update_product("A", "現在のノート", 24, 0)
            with patch("schema.current_timestamps", return_value=("2026-11-13", "2026-11-12T22:00:00Z")):
                receipts.revise_procurement(first, expected_revision_no=0, supplier_id=corrected.id,
                                           purchase_total_yen=1234, reason="伝票訂正")
            suppliers.rename_supplier(corrected.id, "現在の仕入先名")
            suppliers.deactivate_supplier(corrected.id)
        store.cancel_receipt(first)
        receipts.receive("B", 2, 3)
        receipts.receive("A", bottles=1, purchase_total_yen=0)
        store.ship("B", 1)
        before_bytes = self.database.read_bytes()
        for selected in (None, "B"):
            with self.subTest(selected=selected):
                window = self.open_window(selected)
                before = self.receipt_snapshot(window)
                self.show_history(window)
                rows = self.history_rows(window)
                self.assertEqual([row[1] for row in rows], ["A", "B", "A"])
                self.assertEqual(rows[0][2:8], ("現在のノート", "0", "1", "1", "未指定", "0円"))
                self.assertEqual(rows[1][2:8], ("赤ペン", "2", "3", "27", "未指定", "未指定"))
                self.assertEqual(rows[2], ("2026-11-12 00:01", "A", "当時のノート", "1", "2", "8",
                                           "訂正時の仕入先", "1,234円", "取消済み"))
                self.assertEqual(rows[0][-1], "未取消")
                self.assertEqual(window.history_tree.item(str(first), "tags"), ("cancelled",))
                self.assertEqual(self.receipt_snapshot(window), before)
                window.close()
        self.assertEqual(self.database.read_bytes(), before_bytes)
        self.showerror.assert_not_called()

    def test_history_uses_only_readonly_connections_and_selects_on_the_home_database(self):
        _store, receipts = self.history_fixture()
        receipts.receive("A", bottles=1)
        window = self.open_window()
        before_bytes, before = self.database.read_bytes(), self.receipt_snapshot(window)
        with patch("schema._connect", wraps=schema._connect) as connect, \
                patch("schema._initialize_empty") as initialize, patch("schema.migrate_database") as migrate:
            self.show_history(window)
            self.assertEqual([(Path(call.args[0]).resolve(), call.args[1]) for call in connect.call_args_list],
                             [(self.database.resolve(), "ro"), (self.database.resolve(), "ro")])
            initialize.assert_not_called()
            migrate.assert_not_called()
        statements = []
        for reader in (window.history_reader, window.procurement_reader):
            reader._connection.set_trace_callback(statements.append)
        window.history_refresh_button.invoke()
        self.assertTrue(statements)
        self.assertTrue(all(statement.lstrip().startswith("SELECT") for statement in statements))
        for reader in (window.history_reader, window.procurement_reader):
            with self.assertRaises(sqlite3.OperationalError):
                reader._connection.execute("UPDATE products SET stock = stock + 1")
            self.assertEqual(reader._connection.total_changes, 0)
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)

    def test_history_paginates_fifty_receipts_in_id_order_with_correct_button_limits(self):
        store, receipts = self.history_fixture()
        for index in range(101):
            receipts.receive("A" if index % 2 else "B", bottles=1)
        expected = [item.id for item in store.list_stock_history(kind="receipt", limit=200).items]
        window = self.open_window()
        before = self.receipt_snapshot(window)
        self.show_history(window)
        for page, size in ((1, 50), (2, 50), (3, 1)):
            self.assertEqual([int(item) for item in window.history_tree.get_children()],
                             expected[(page - 1) * 50:page * 50])
            self.assertEqual(window.history_pager.page_number, page)
            self.assertIn(f"表示 {size}件", window.history_page_var.get())
            self.assertNotIn("101", window.history_page_var.get())
            self.assertEqual(window.history_previous_button.instate(["disabled"]), page == 1)
            self.assertEqual(window.history_next_button.instate(["disabled"]), page == 3)
            window.history_next_button.invoke()
        for page in (2, 1):
            window.history_previous_button.invoke()
            self.assertEqual([int(item) for item in window.history_tree.get_children()],
                             expected[(page - 1) * 50:page * 50])
        window.history_previous_button.invoke()
        self.assertEqual(window.history_pager.page_number, 1)
        self.assertEqual(self.receipt_snapshot(window), before)

    def test_history_exact_page_boundary_and_refresh_return_to_latest_first_page(self):
        store, receipts = self.history_fixture()
        for _ in range(50):
            receipts.receive("A", bottles=1)
        window = self.open_window()
        self.show_history(window)
        self.assertTrue(window.history_next_button.instate(["disabled"]))
        receipts.receive("B", bottles=2)
        window.history_refresh_button.invoke()
        self.assertEqual(self.history_rows(window)[0][1], "B")
        self.assertEqual(len(self.history_rows(window)), 50)
        self.assertFalse(window.history_next_button.instate(["disabled"]))
        window.history_next_button.invoke()
        self.assertEqual(len(self.history_rows(window)), 1)
        self.assertTrue(window.history_next_button.instate(["disabled"]))
        newest = store.list_stock_history(kind="receipt").items[0].id
        receipts.revise_procurement(newest, expected_revision_no=0, purchase_total_yen=500)
        store.cancel_receipt(newest)
        window.history_refresh_button.invoke()
        self.assertEqual(window.history_pager.page_number, 1)
        self.assertEqual(self.history_rows(window)[0][7:], ("500円", "取消済み"))
        self.assertTrue(window.history_previous_button.instate(["disabled"]))

    def test_history_refreshes_after_receipt_without_resetting_duplicate_save_guard(self):
        window = self.receipt_window()
        self.show_history(window)
        window.tabs.select(window.receipt_frame)
        self.pump()
        window.receipt_button.invoke()
        self.assertTrue(window._receipt_saved)
        self.show_history(window)
        self.assertEqual(len(self.history_rows(window)), 1)
        self.assertEqual(self.history_rows(window)[0][3:6], ("1", "2", "8"))
        window.tabs.select(window.receipt_frame)
        self.pump()
        with patch.object(window.receipt_store, "receive") as receive:
            window.receipt_button.invoke()
            window.receive_stock()
            receive.assert_not_called()
        self.assertTrue(window.receipt_button.instate(["disabled"]))
        self.assertEqual(window.receipt_store.get_product("A").stock, 8)

    def test_history_failure_preserves_uncertain_save_guard_and_allows_read_only_confirmation(self):
        window = self.receipt_window()
        original = window.receipt_store.receive

        def lost_response(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("saved response lost")

        with patch.object(window.receipt_store, "receive", side_effect=lost_response):
            window.receive_stock()
        self.assertTrue(window._blocked)
        draft = self.receipt_input(window)
        self.show_history(window)
        with patch.object(window.history_reader, "list_stock_history", side_effect=OSError("read failed")):
            self.assertFalse(window.load_history())
        self.assertTrue(window._blocked)
        self.assertTrue(window.load_history())
        self.assertEqual(len(self.history_rows(window)), 1)
        self.assertEqual(self.receipt_input(window), draft)
        with patch.object(window.receipt_store, "receive") as receive, patch.object(window.store, "add_supplier") as add:
            window.receive_stock()
            window.add_supplier()
            receive.assert_not_called()
            add.assert_not_called()
        self.assertTrue(window.receipt_button.instate(["disabled"]))

    def test_history_reader_open_failures_report_errors_release_partial_connection_and_allow_retry(self):
        window = self.open_window()
        with patch("procurement_gui.HistoryReader", side_effect=OSError("history open failed")):
            self.show_history(window)
        self.assertIn("history open failed", self.error_text())
        self.assertIsNone(window.history_reader)
        reader = procurement_gui.HistoryReader(self.database)
        with patch("procurement_gui.HistoryReader", return_value=reader), \
                patch("procurement_gui.ReceiptProcurementReader", side_effect=OSError("procurement open failed")), \
                patch.object(reader, "close", wraps=reader.close) as close:
            self.assertFalse(window.load_history())
            close.assert_called_once_with()
        self.assertIn("procurement open failed", self.error_text())
        self.assertIsNone(window.history_reader)
        with self.assertRaises(sqlite3.ProgrammingError):
            reader.list_stock_history()
        self.assertTrue(window.load_history())
        self.assertEqual(window.history_status_var.get(), "履歴がありません。")

    def test_history_list_and_partial_procurement_failures_do_not_masquerade_as_success(self):
        _store, receipts = self.history_fixture()
        receipts.receive("A", bottles=1)
        receipts.receive("B", bottles=1)
        window = self.open_window()
        self.show_history(window)
        for reader, method in ((window.history_reader, "list_stock_history"),
                               (window.procurement_reader, "get_procurement")):
            original = getattr(reader, method)
            calls = []

            def fail(*args, **kwargs):
                calls.append(args)
                if method == "list_stock_history" or len(calls) == 2:
                    raise sqlite3.OperationalError("injected read failure")
                return original(*args, **kwargs)

            with self.subTest(method=method), patch.object(reader, method, side_effect=fail):
                self.assertFalse(window.load_history())
            self.assertEqual(len(calls), 1 if method == "list_stock_history" else 2)
            self.assertEqual(self.history_rows(window), [])
            self.assertEqual(window.history_pager.items, ())
            self.assertEqual(window.history_page_var.get(), "未取得")
            self.assertIn("取得・表示できません", window.history_status_var.get())
            self.assertIn("injected read failure", self.error_text())
            self.assertTrue(window.history_previous_button.instate(["disabled"]))
            self.assertTrue(window.history_next_button.instate(["disabled"]))
            self.assertFalse(window.history_refresh_button.instate(["disabled"]))
            self.assertTrue(window.load_history())
            self.assertEqual(len(self.history_rows(window)), 2)

    def test_history_render_failure_discards_partial_rows_and_allows_retry(self):
        _store, receipts = self.history_fixture()
        receipts.receive("A", bottles=1)
        receipts.receive("B", bottles=1)
        window = self.open_window()
        self.show_history(window)
        original = window.history_tree.insert
        calls = []

        def fail(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise tk.TclError("injected display failure")
            return original(*args, **kwargs)

        with patch.object(window.history_tree, "insert", side_effect=fail):
            self.assertFalse(window.load_history())
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.history_rows(window), [])
        self.assertIn("injected display failure", self.error_text())
        self.assertEqual(window.history_page_var.get(), "未取得")
        self.assertTrue(window.load_history())
        self.assertEqual(len(self.history_rows(window)), 2)

    def test_history_paging_failure_invalidates_page_and_refresh_recovers(self):
        _store, receipts = self.history_fixture()
        for _ in range(51):
            receipts.receive("A", bottles=1)
        window = self.open_window()
        self.show_history(window)
        with patch.object(window.procurement_reader, "get_procurement", side_effect=OSError("page failed")):
            window.history_next_button.invoke()
        self.assertEqual(self.history_rows(window), [])
        self.assertEqual(window.history_page_var.get(), "未取得")
        self.assertTrue(window.history_previous_button.instate(["disabled"]))
        window.history_refresh_button.invoke()
        self.assertEqual(window.history_pager.page_number, 1)
        self.assertEqual(len(self.history_rows(window)), 50)

    def test_history_clear_display_failure_still_reports_error_and_allows_retry(self):
        _store, receipts = self.history_fixture()
        receipts.receive("A", bottles=1)
        window = self.open_window()
        self.show_history(window)
        with patch.object(window.history_tree, "delete", side_effect=tk.TclError("display clear failed")):
            self.assertFalse(window.load_history())
        self.assertEqual(window.history_page_var.get(), "未取得")
        self.assertIn("取得・表示できません", window.history_status_var.get())
        self.assertIn("display clear failed", self.error_text())
        self.assertTrue(window.history_previous_button.instate(["disabled"]))
        self.assertTrue(window.history_next_button.instate(["disabled"]))
        self.assertFalse(window.history_refresh_button.instate(["disabled"]))
        self.assertTrue(window.load_history())
        self.assertEqual(len(self.history_rows(window)), 1)

    def test_history_read_reentry_cannot_save_close_or_fetch_again(self):
        window = self.receipt_window()
        self.show_history(window)
        original = window.history_reader.list_stock_history

        def reenter(**kwargs):
            self.assertTrue(window.history_refresh_button.instate(["disabled"]))
            self.assertTrue(window.receipt_button.instate(["disabled"]))
            self.assertFalse(window.load_history())
            window.receive_stock()
            window.add_supplier()
            window.close()
            self.assertTrue(window.winfo_exists())
            return original(**kwargs)

        with patch.object(window.history_reader, "list_stock_history", side_effect=reenter) as listing, \
                patch.object(window.receipt_store, "receive") as receive, patch.object(window.store, "add_supplier") as add:
            self.assertTrue(window.load_history())
            listing.assert_called_once_with(kind="receipt", limit=50, cursor=None)
            receive.assert_not_called()
            add.assert_not_called()
        self.assertFalse(window._busy)

    def test_history_connections_close_once_for_all_exit_paths_and_late_actions_are_ignored(self):
        for exit_method in ("button", "native", "parent"):
            with self.subTest(exit=exit_method):
                window = self.open_window()
                self.show_history(window)
                readers = (window.history_reader, window.procurement_reader)
                with patch.object(readers[0], "close", wraps=readers[0].close) as history, \
                        patch.object(readers[1], "close", wraps=readers[1].close) as procurement:
                    if exit_method == "button":
                        window.close_button.invoke()
                    elif exit_method == "native":
                        self.root.tk.call("destroy", window._w)
                    else:
                        self.close_root()
                    window.close()
                    window.destroy()
                    self.assertFalse(window.load_history())
                    window._history_tab_changed(None)
                    history.assert_called_once_with()
                    procurement.assert_called_once_with()
                for reader in readers:
                    with self.assertRaises(sqlite3.ProgrammingError):
                        reader._connection.execute("SELECT 1")

    def test_history_compact_layout_scrolls_and_keeps_controls_visible_in_both_tabs(self):
        _store, receipts = self.history_fixture()
        # 拡大に追従する一覧でも、50件ページは縦スクロールできることを検証する。
        for _ in range(51):
            receipts.receive("A", bottles=1)
        self.root.deiconify()
        window = self.open_window()
        size = (window.winfo_width(), window.winfo_height())
        self.show_history(window)
        self.assertEqual((window.winfo_width(), window.winfo_height()), size)
        self.assertLessEqual(size[0], 900)
        self.assertLessEqual(size[1], window.winfo_screenheight())
        self.assertEqual(int(window.history_tree.cget("height")), 3)
        self.assertEqual(len(window.history_tree.get_children()), 50)
        self.assertFalse(window.history_next_button.instate(["disabled"]))
        self.assertEqual([window.history_tree.heading(column, "text") for column in window.history_tree["columns"]],
                         ["登録日時（日本時間）", "商品コード", "商品名", "入荷ケース数", "入荷バラ数量",
                          "入荷総数量", "仕入先", "税込仕入合計金額", "取消状態"])
        self.assertLess(window.history_tree.xview()[1], 1)
        self.assertLess(window.history_tree.yview()[1], 1)
        window.history_tree.xview_moveto(1)
        window.history_tree.yview_moveto(1)
        self.pump()
        self.assertEqual(window.history_tree.xview()[1], 1)
        self.assertEqual(window.history_tree.yview()[1], 1)
        for frame, controls in ((window.history_frame, (window.history_tree, window.history_refresh_button,
                                                      window.history_previous_button, window.history_next_button)),
                                (window.receipt_frame, (window.receipt_cases_entry, window.receipt_units_entry,
                                                       window.receipt_supplier_combo, window.receipt_total_entry,
                                                       window.receipt_button))):
            window.tabs.select(frame)
            self.pump()
            for control in controls:
                self.assertTrue(control.winfo_viewable())
                self.assertGreaterEqual(control.winfo_rootx(), window.winfo_rootx())
                self.assertLessEqual(control.winfo_rootx() + control.winfo_width(),
                                     window.winfo_rootx() + window.winfo_width())
                self.assertLessEqual(control.winfo_rooty() + control.winfo_height(),
                                     window.winfo_rooty() + window.winfo_height())
        self.assertEqual(self.root.winfo_children(), [window])
        self.assertFalse(any(isinstance(child, tk.Toplevel) for child in window.winfo_children()))

    def test_history_enter_and_double_click_do_not_mutate_or_open_another_window(self):
        _store, receipts = self.history_fixture()
        receipts.receive("A", bottles=1)
        self.root.deiconify()
        window = self.open_window("A")
        self.show_history(window)
        before, children = self.receipt_snapshot(window), set(window.winfo_children())
        escaped = Mock()
        command = self.root.bind_all("<Return>", escaped, add="+")
        self.addCleanup(lambda: self.root is not None and self.root.deletecommand(command))
        with patch.object(window.receipt_store, "receive") as receive, patch.object(window.store, "add_supplier") as add:
            for widget in (window.history_tree, window.history_refresh_button,
                           window.history_previous_button, window.history_next_button):
                widget.focus_force()
                self.pump()
                for sequence, options in (("<Return>", {}), ("<KeyRelease-Return>", {}),
                                          ("<Return>", {"state": 0x20000}),
                                          ("<KeyRelease-Return>", {"state": 0x20000})):
                    widget.event_generate(sequence, **options)
                    self.pump()
            item = window.history_tree.get_children()[0]
            window.history_tree.selection_set(item)
            self.assertEqual(window.history_tree.bind("<Double-1>"), "")
            receive.assert_not_called()
            add.assert_not_called()
        escaped.assert_not_called()
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(set(window.winfo_children()), children)

    def select_receipt(self, window, receipt_id):
        window.history_tree.selection_set(str(receipt_id))
        self.pump()
        self.assertEqual(window._revision.receipt_movement_id, receipt_id)

    def revision_window(self, **fields):
        store, receipts = self.history_fixture()
        receipts.receive("A", 1, 2, **fields)
        target = store.list_stock_history(kind="receipt").items[0].id
        receipts.receive("B", bottles=3, purchase_total_yen=42)
        window = self.open_window("A")
        self.show_history(window)
        self.select_receipt(window, target)
        return window, target

    def revision_input(self, window):
        return (window.revision_supplier_combo.get(), window.revision_total_var.get(),
                window.revision_reason_var.get())

    def assert_only_procurement_changed(self, before, after, receipt_id):
        for table in before.keys() - {"receipt_procurement_revisions"}:
            self.assertEqual(after[table], before[table], table)
        original = before["receipt_procurement_revisions"]
        revisions = after["receipt_procurement_revisions"]
        self.assertTrue(all(row in revisions for row in original))
        self.assertEqual([row for row in revisions if row[0] != receipt_id],
                         [row for row in original if row[0] != receipt_id])

    def test_supplier_compact_rows_scroll_and_registration_close_share_one_row_without_spacers(self):
        with closing(SupplierStore(self.database)) as store:
            for index in range(20):
                store.add_supplier(f"仕入先{index:02d}")
        self.root.deiconify()
        window = self.open_window()
        self.assertEqual(int(window.tree.cget("height")), 2)
        self.assertEqual(len(self.rows(window)), 20)
        self.assertLess(window.tree.yview()[1], 1)
        window.tree.yview_moveto(1)
        self.pump()
        self.assertEqual(window.tree.yview()[1], 1)
        self.assertTrue(window.tree.cget("yscrollcommand"))
        body = window.tree.master
        self.assertEqual(body.grid_rowconfigure(1)["weight"], 1)
        self.assertEqual(body.grid_rowconfigure(3)["weight"], 3)
        self.assertEqual({child.grid_info()["row"] for child in body.grid_slaves()}, set(range(4)))
        self.assertEqual(window.close_button.grid_info()["row"], window.name_entry.grid_info()["row"])
        gap = window.tabs.winfo_y() - (window.name_entry.winfo_y() + window.name_entry.winfo_height())
        self.assertLessEqual(gap, 9)
        minimum = window.minsize()
        self.assertEqual(minimum, (window.winfo_reqwidth(), window.winfo_reqheight()))
        self.assertEqual((window.winfo_width(), window.winfo_height()), minimum)
        self.assertEqual(window.tree.winfo_height(), window.tree.winfo_reqheight())
        for button in (window.rename_button, window.deactivate_button, window.reactivate_button):
            self.assertEqual(button.grid_info()["row"], 0)
        self.assertLess(window.rename_button.master.winfo_reqheight(), window.tree.winfo_reqheight())

    def test_compact_minimum_and_expansion_keep_both_lists_and_all_edit_controls_visible(self):
        self.root.deiconify()
        window, _target = self.revision_window()
        minimum = window.minsize()
        window.geometry(f"{minimum[0]}x{minimum[1]}")
        self.pump()
        supplier_height, history_height = window.tree.winfo_height(), window.history_tree.winfo_height()
        for frame, controls in (
            (window.receipt_frame, (window.receipt_product_label, window.receipt_code_label,
                                   window.receipt_case_size_label, window.receipt_cases_entry,
                                   window.receipt_units_entry, window.receipt_supplier_combo,
                                   window.receipt_total_entry, window.receipt_button)),
            (window.history_frame, (window.history_tree, window.revision_supplier_combo,
                                   window.revision_total_entry, window.revision_reason_entry,
                                   window.revision_button, window.history_refresh_button,
                                   window.history_previous_button, window.history_next_button)),
        ):
            window.tabs.select(frame)
            self.pump()
            controls = (*controls, window.name_entry, window.save_button, window.close_button,
                        window.rename_button, window.deactivate_button, window.reactivate_button)
            # 入力欄だけでなく、説明ラベルの文字も最小サイズで収まることを確認する。
            for parent in (frame, window.revision_frame, window.tree.master):
                controls += tuple(child for child in parent.winfo_children()
                                  if isinstance(child, ttk.Label) and child.winfo_viewable() and child not in controls)
            for control in controls:
                with self.subTest(control=str(control)):
                    self.assertTrue(control.winfo_viewable())
                    self.assertGreaterEqual(control.winfo_rootx(), window.winfo_rootx())
                    self.assertGreaterEqual(control.winfo_rooty(), window.winfo_rooty())
                    self.assertLessEqual(control.winfo_rootx() + control.winfo_width(),
                                         window.winfo_rootx() + window.winfo_width())
                    self.assertLessEqual(control.winfo_rooty() + control.winfo_height(),
                                         window.winfo_rooty() + window.winfo_height())
                    if isinstance(control, (ttk.Label, ttk.Button)):
                        self.assertGreaterEqual(control.winfo_width(), control.winfo_reqwidth())
                        self.assertGreaterEqual(control.winfo_height(), control.winfo_reqheight())
            for index, first in enumerate(controls):
                for second in controls[index + 1:]:
                    horizontal = (first.winfo_rootx() < second.winfo_rootx() + second.winfo_width()
                                  and second.winfo_rootx() < first.winfo_rootx() + first.winfo_width())
                    vertical = (first.winfo_rooty() < second.winfo_rooty() + second.winfo_height()
                                and second.winfo_rooty() < first.winfo_rooty() + first.winfo_height())
                    self.assertFalse(horizontal and vertical, (str(first), str(second)))
        self.assertEqual({child.grid_info()["row"] for child in window.revision_frame.grid_slaves()}, {0, 1, 2})
        self.assertLessEqual(window.revision_frame.winfo_height(), 130)
        window.geometry(f"{minimum[0] + 200}x{minimum[1] + 120}")
        self.pump()
        self.assertGreater(window.tree.winfo_height(), supplier_height)
        self.assertGreater(window.history_tree.winfo_height(), history_height)
        self.assertEqual(self.root.winfo_children(), [window])

    def test_revision_without_selection_never_calls_writer_and_refresh_clears_old_target(self):
        window, target = self.revision_window()
        window.history_refresh_button.invoke()
        self.pump()
        self.assertIsNone(window._revision)
        self.assertTrue(window.revision_button.instate(["disabled"]))
        with patch.object(window.receipt_store, "revise_procurement") as revise:
            window.revision_button.invoke()
            window.revise_procurement()
            revise.assert_not_called()
        self.select_receipt(window, target)
        window.history_tree.selection_remove(str(target))
        self.pump()
        self.assertIsNone(window._revision)
        self.assertTrue(window.revision_button.instate(["disabled"]))

    def test_revision_selection_reads_latest_exact_id_without_writing_and_preserves_tab_drafts(self):
        window, target = self.revision_window()
        supplier = window.store.add_supplier("訂正済み仕入先")
        updated = window.receipt_store.revise_procurement(
            target, expected_revision_no=0, supplier_id=supplier.id, purchase_total_yen=0)
        window.history_tree.selection_remove(str(target))
        self.pump()
        before, before_bytes = self.receipt_snapshot(window), self.database.read_bytes()
        with patch.object(window.procurement_reader, "get_procurement",
                          wraps=window.procurement_reader.get_procurement) as read, \
                patch.object(window.receipt_store, "revise_procurement") as revise:
            self.select_receipt(window, target)
            read.assert_called_once_with(target)
            self.assertEqual(window._revision, updated)
            self.assertEqual(window._revision_suppliers[window.revision_supplier_combo.current()], supplier.id)
            self.assertEqual(window.revision_total_var.get(), "0")
            window.revision_reason_var.set("日本語の訂正理由入力中")
            self.fill_receipt(window, cases="2", units="3", total="00700")
            window.name_var.set("登録入力中")
            drafts = (self.revision_input(window), self.receipt_input(window), window.name_var.get())
            window.tabs.select(window.receipt_frame)
            self.pump()
            self.show_history(window)
            self.assertEqual((self.revision_input(window), self.receipt_input(window), window.name_var.get()), drafts)
            revise.assert_not_called()
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)
        self.assertEqual(window.procurement_reader._connection.total_changes, 0)

    def test_revision_supplier_and_total_delegate_expected_version_and_only_append_target_revision(self):
        window, target = self.revision_window()
        supplier = window.store.add_supplier("選択した仕入先")
        window.refresh_revision_choices()
        window.revision_supplier_combo.current(window._revision_suppliers.index(supplier.id))
        window.revision_total_var.set("001234")
        window.revision_reason_var.set(" 任意の理由 ")
        before = self.receipt_snapshot(window)
        with patch.object(window.receipt_store, "revise_procurement",
                          wraps=window.receipt_store.revise_procurement) as revise, \
                patch.object(window.procurement_reader, "get_procurement",
                             wraps=window.procurement_reader.get_procurement) as read:
            window.revision_button.invoke()
            revise.assert_called_once_with(target, expected_revision_no=0, supplier_id=supplier.id,
                                           purchase_total_yen=1234, reason=" 任意の理由 ")
            read.assert_called_once_with(target)
        self.assertEqual(window.history_tree.item(str(target), "values")[6:8], (supplier.name, "1,234円"))
        self.assertEqual(window._revision.revision_no, 1)
        self.assertEqual(window._revision.reason, "任意の理由")
        self.assertEqual(window.revision_reason_var.get(), "")
        self.assertIn("訂正しました", window.history_status_var.get())
        self.assertTrue(window.revision_button.instate(["disabled"]))
        self.assert_only_procurement_changed(before, self.receipt_snapshot(window), target)
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)
        self.root.refresh_after_stock_change.assert_not_called()
        self.root.begin_stock_operation.assert_not_called()

    def test_revision_null_zero_clear_and_reentry_use_api_historical_reason_requirements(self):
        window, target = self.revision_window()
        before = self.receipt_snapshot(window)
        self.assertEqual(window.revision_total_var.get(), "")
        window.revision_total_var.set("0")
        window.revision_button.invoke()
        self.assertEqual(window._revision.purchase_total_yen, 0)
        self.assertEqual(window.history_tree.set(str(target), "total"), "0円")
        for amount, expected in (("", None), ("0", 0)):
            window.revision_total_var.set(amount)
            snapshot, draft = self.receipt_snapshot(window), self.revision_input(window)
            with patch.object(window.receipt_store, "revise_procurement",
                              wraps=window.receipt_store.revise_procurement) as revise:
                window.revision_button.invoke()
                self.assertEqual(revise.call_count, 1)
            self.assertEqual(self.receipt_snapshot(window), snapshot)
            self.assertEqual(self.revision_input(window), draft)
            self.assertFalse(window.revision_button.instate(["disabled"]))
            window.revision_reason_var.set("伝票確認")
            window.revision_button.invoke()
            self.assertEqual(window._revision.purchase_total_yen, expected)
            self.assertEqual(window.history_tree.set(str(target), "total"), "未指定" if expected is None else "0円")
        self.assertEqual([row.purchase_total_yen for row in window.procurement_reader.list_procurement_history(target)],
                         [None, 0, None, 0])
        self.assert_only_procurement_changed(before, self.receipt_snapshot(window), target)

    def test_revision_reason_limits_newlines_and_trimming_are_validated_by_existing_api(self):
        window, target = self.revision_window(purchase_total_yen=100)
        window.revision_total_var.set("200")
        for reason in ("", " \u3000 ", "あ" * 201, "確認\n訂正", "確認\r訂正", "確認\v訂正", "確認\u2028訂正"):
            with self.subTest(reason=reason):
                window.revision_reason_var.set(reason)
                before, draft = self.receipt_snapshot(window), self.revision_input(window)
                with patch.object(window.receipt_store, "revise_procurement",
                                  wraps=window.receipt_store.revise_procurement) as revise:
                    window.revision_button.invoke()
                    revise.assert_called_once()
                self.assertEqual(self.receipt_snapshot(window), before)
                self.assertEqual(self.revision_input(window), draft)
        window.revision_reason_var.set(" \u3000" + "あ" * 200 + "\t ")
        window.revision_button.invoke()
        self.assertEqual(window._revision.reason, "あ" * 200)
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)

    def test_revision_supplier_clear_and_reentry_require_reason_after_initial_optional_input(self):
        window, target = self.revision_window()
        supplier = window.store.add_supplier("初回入力先")
        window.refresh_revision_choices()
        window.revision_supplier_combo.current(window._revision_suppliers.index(supplier.id))
        window.revision_button.invoke()
        self.assertEqual(window._revision.supplier_id, supplier.id)
        for identifier in (None, supplier.id):
            window.revision_supplier_combo.current(window._revision_suppliers.index(identifier))
            window.revision_supplier_combo.event_generate("<<ComboboxSelected>>")
            self.pump()
            before = self.receipt_snapshot(window)
            window.revise_procurement()
            self.assertEqual(self.receipt_snapshot(window), before)
            window.revision_reason_var.set("仕入先の訂正")
            window.revision_button.invoke()
            self.assertEqual(window._revision.supplier_id, identifier)
        self.assertEqual([row.supplier_id for row in window.procurement_reader.list_procurement_history(target)],
                         [None, supplier.id, None, supplier.id])

    def test_revision_no_change_keeps_all_database_bytes_and_does_not_append_version(self):
        window, target = self.revision_window(purchase_total_yen=100)
        before, before_bytes = self.receipt_snapshot(window), self.database.read_bytes()
        window.revision_reason_var.set("変更なし")
        window.revision_button.invoke()
        self.assertEqual(window._revision.revision_no, 0)
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 1)
        self.assertIn("変更がない", window.history_status_var.get())
        self.showerror.assert_not_called()

    def test_revision_invalid_money_preserves_draft_and_api_enforces_integer_range(self):
        window, target = self.revision_window()
        for amount in ("-1", "10000000", "1.0", "１", "abc", "9" * 5000):
            with self.subTest(amount=amount[:20]):
                window.revision_total_var.set(amount)
                before, draft = self.receipt_snapshot(window), self.revision_input(window)
                window.revision_button.invoke()
                self.assertEqual(self.receipt_snapshot(window), before)
                self.assertEqual(self.revision_input(window), draft)
                self.assertIn("0〜9,999,999円", self.error_text())
        window.revision_total_var.set("9999999")
        window.revision_button.invoke()
        self.assertEqual(window._revision.purchase_total_yen, 9_999_999)
        self.assertEqual(window.history_tree.set(str(target), "total"), "9,999,999円")

    def test_revision_saved_inactive_supplier_and_historical_name_remain_unchanged(self):
        with closing(SupplierStore(self.database)) as suppliers:
            saved = suppliers.add_supplier("当時の名称")
            other = suppliers.add_supplier("選択不可の無効先")
            suppliers.deactivate_supplier(other.id)
        window, target = self.revision_window(supplier_id=saved.id)
        window.store.rename_supplier(saved.id, "現在の名称")
        window.store.deactivate_supplier(saved.id)
        window._refresh_suppliers()
        self.assertIn("当時の名称", window.revision_supplier_combo.get())
        self.assertEqual(window._revision_suppliers, (None, saved.id))
        window.refresh_revision_choices()
        self.assertEqual(window._revision_suppliers[window.revision_supplier_combo.current()], saved.id)
        window.revision_total_var.set("10")
        window.revision_button.invoke()  # 初めての金額入力は、仕入先入力済みでも理由任意。
        self.assertEqual(window._revision.supplier_id, saved.id)
        self.assertEqual(window._revision.supplier_name_snapshot, "当時の名称")
        self.assertEqual(window.history_tree.set(str(target), "supplier"), "当時の名称")
        self.showerror.assert_not_called()

    def test_revision_candidate_refresh_keeps_id_and_expiration_requires_explicit_reselection(self):
        window, _target = self.revision_window()
        supplier = window.store.add_supplier("Z選択先")
        window.refresh_revision_choices()
        window.revision_supplier_combo.current(window._revision_suppliers.index(supplier.id))
        window.store.add_supplier("A並び順変更")
        window.store.rename_supplier(supplier.id, "B名称変更")
        window._refresh_suppliers()
        self.assertEqual(window._revision_suppliers[window.revision_supplier_combo.current()], supplier.id)
        self.assertIn("B名称変更", window.revision_supplier_combo.get())
        window.store.deactivate_supplier(supplier.id)
        window.refresh_revision_choices()
        self.assertEqual(window.revision_supplier_combo.current(), -1)
        self.assertEqual(window.revision_supplier_combo.get(), "")
        before = self.receipt_snapshot(window)
        with patch.object(window.receipt_store, "revise_procurement") as revise:
            window.revise_procurement()
            revise.assert_not_called()
        self.assertEqual(self.receipt_snapshot(window), before)
        window.store.reactivate_supplier(supplier.id)
        window.refresh_revision_choices()
        self.assertEqual(window.revision_supplier_combo.current(), -1)
        after_reactivation = self.receipt_snapshot(window)
        window.refresh_revision_choices()
        self.assertEqual(self.receipt_snapshot(window), after_reactivation)
        window.revision_supplier_combo.current(0)
        window.refresh_revision_choices()
        self.assertEqual(window.revision_supplier_combo.current(), 0)
        window.revise_procurement()
        self.assertIn("変更がない", window.history_status_var.get())

    def test_revision_newly_inactive_supplier_is_rechecked_at_save_without_partial_update(self):
        window, _target = self.revision_window()
        supplier = window.store.add_supplier("保存前に失効")
        window.refresh_revision_choices()
        window.revision_supplier_combo.current(window._revision_suppliers.index(supplier.id))
        window.revision_total_var.set("10")
        window.store.deactivate_supplier(supplier.id)
        before, draft = self.receipt_snapshot(window), self.revision_input(window)
        window.revision_button.invoke()
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.revision_input(window), draft)
        self.assertIn("有効な仕入先", self.error_text())

    def test_revision_cancelled_receipt_is_readable_but_never_savable(self):
        window, target = self.revision_window(purchase_total_yen=100)
        with closing(InventoryStore(self.database)) as store:
            store.cancel_receipt(target)
        window.history_refresh_button.invoke()
        self.select_receipt(window, target)
        before = self.receipt_snapshot(window)
        self.assertEqual(window.revision_total_var.get(), "100")
        self.assertIn("取消済み", window.revision_selection_var.get())
        for control in (window.revision_supplier_combo, window.revision_total_entry,
                        window.revision_reason_entry, window.revision_button):
            self.assertTrue(control.instate(["disabled"]))
        with patch.object(window.receipt_store, "revise_procurement") as revise:
            window.revision_button.invoke()
            window.revise_procurement()
            revise.assert_not_called()
        self.assertEqual(self.receipt_snapshot(window), before)

    def test_revision_concurrent_change_requires_refresh_and_never_overwrites_old_version(self):
        window, target = self.revision_window()
        with closing(ReceiptStore(self.database)) as concurrent:
            concurrent.revise_procurement(target, expected_revision_no=0, purchase_total_yen=10)
        window.revision_total_var.set("20")
        window.revision_reason_var.set("古い表示からの訂正")
        before, draft = self.receipt_snapshot(window), self.revision_input(window)
        window.revision_button.invoke()
        self.assertIn("再取得", self.error_text())
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.revision_input(window), draft)
        self.assertTrue(window.revision_button.instate(["disabled"]))
        window.revision_reason_var.set("編集しても競合を解除しない")
        with patch.object(window.receipt_store, "revise_procurement") as revise:
            window.revise_procurement()
            revise.assert_not_called()
        window.history_refresh_button.invoke()
        self.select_receipt(window, target)
        self.assertEqual(window.revision_total_var.get(), "10")
        self.assertEqual(window._revision.revision_no, 1)
        window.revision_total_var.set("20")
        window.revision_reason_var.set("最新を確認して訂正")
        window.revision_button.invoke()
        self.assertEqual(window._revision.revision_no, 2)
        self.assert_only_procurement_changed(before, self.receipt_snapshot(window), target)

    def test_revision_cancellation_after_selection_is_rejected_by_existing_api(self):
        window, target = self.revision_window()
        with closing(InventoryStore(self.database)) as store:
            store.cancel_receipt(target)
        before = self.receipt_snapshot(window)
        window.revision_total_var.set("10")
        window.revision_button.invoke()
        self.assertIn("取消済み", self.error_text())
        self.assertNotIn("訂正しました", window.history_status_var.get())
        self.assertEqual(self.receipt_snapshot(window), before)

    def test_revision_reentry_close_and_repeated_save_are_guarded_until_next_edit(self):
        window, target = self.revision_window()
        window.revision_total_var.set("10")
        original = window.receipt_store.revise_procurement

        def reenter(*args, **kwargs):
            for button in (window.revision_button, window.close_button, window.receipt_button,
                           window.save_button, window.history_refresh_button):
                self.assertTrue(button.instate(["disabled"]))
            window.revise_procurement()
            window.receive_stock()
            window.add_supplier()
            self.assertFalse(window.load_history())
            window.close()
            self.assertTrue(window.winfo_exists())
            return original(*args, **kwargs)

        with patch.object(window.receipt_store, "revise_procurement", side_effect=reenter) as revise, \
                patch.object(window.receipt_store, "receive") as receive, patch.object(window.store, "add_supplier") as add:
            window.revision_button.invoke()
            window.revision_button.invoke()
            window.revise_procurement()
            self.pump()
            window.revise_procurement()
            revise.assert_called_once()
            receive.assert_not_called()
            add.assert_not_called()
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)
        window.revision_total_var.set("20")
        window.revision_reason_var.set("次の訂正")
        self.assertFalse(window.revision_button.instate(["disabled"]))
        window.revision_button.invoke()
        self.assertEqual(window._revision.revision_no, 2)

    def test_revision_error_dialog_cannot_reenter_and_busy_failure_allows_explicit_retry(self):
        window, target = self.revision_window()
        window.revision_total_var.set("10")
        draft = self.revision_input(window)

        def reenter(*_args, **_kwargs):
            window.revise_procurement()
            window.close()
            self.assertTrue(window.winfo_exists())

        with patch.object(window.receipt_store, "revise_procurement",
                          side_effect=schema.DatabaseBusyError(schema.DB_BUSY_MESSAGE)) as revise:
            self.showerror.side_effect = reenter
            window.revision_button.invoke()
            revise.assert_called_once()
            self.showerror.side_effect = None
        self.assertEqual(self.revision_input(window), draft)
        self.assertFalse(window._blocked)
        self.assertFalse(window.revision_button.instate(["disabled"]))
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 1)
        window.revision_button.invoke()
        self.assertEqual(window._revision.revision_no, 1)

    def test_revision_failed_commit_preserves_database_draft_and_blocks_unknown_result(self):
        window, _target = self.revision_window()
        window.revision_total_var.set("10")
        before, before_bytes, draft = self.receipt_snapshot(window), self.database.read_bytes(), self.revision_input(window)
        commits = []

        def deny_commit(action, argument, *_unused):
            if action == sqlite3.SQLITE_TRANSACTION and argument == "COMMIT":
                commits.append(argument)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        window.receipt_store._connection.set_authorizer(deny_commit)
        try:
            window.revision_button.invoke()
        finally:
            window.receipt_store._connection.set_authorizer(None)
        self.assertEqual(commits, ["COMMIT"])
        self.assertFalse(window.receipt_store._connection.in_transaction)
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)
        self.assertEqual(self.revision_input(window), draft)
        self.assertIn("保存結果を確認できません", self.error_text())
        with patch.object(window.receipt_store, "revise_procurement") as revise:
            window.revise_procurement()
            revise.assert_not_called()

    def test_revision_saved_response_loss_keeps_draft_and_never_replays_even_after_read_refresh(self):
        window, target = self.revision_window()
        window.revision_total_var.set("10")
        draft, before = self.revision_input(window), self.receipt_snapshot(window)
        original = window.receipt_store.revise_procurement

        def lose_response(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("saved response lost")

        with patch.object(window.receipt_store, "revise_procurement", side_effect=lose_response) as revise:
            window.revision_button.invoke()
            self.assertEqual(self.revision_input(window), draft)
            self.assertIn("保存結果を確認できません", self.error_text())
            self.assertNotIn("訂正しました", window.history_status_var.get())
            window.revise_procurement()
            window.history_refresh_button.invoke()
            self.select_receipt(window, target)
            window.revision_total_var.set("20")
            window.revision_reason_var.set("再送禁止")
            window.revise_procurement()
            revise.assert_called_once()
        self.assertEqual(window._revision.purchase_total_yen, 10)
        self.assertTrue(window._blocked)
        self.assertTrue(window.revision_button.instate(["disabled"]))
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)
        self.assert_only_procurement_changed(before, self.receipt_snapshot(window), target)

    def test_revision_post_save_read_choices_and_render_failures_report_saved_and_require_refresh(self):
        window, target = self.revision_window()
        for index, (owner, method, error) in enumerate((
            (window.procurement_reader, "get_procurement", OSError("latest read failed")),
            (window.store, "list_suppliers", OSError("choices read failed")),
            (window.history_tree, "set", tk.TclError("row display failed")),
            (window, "_display_revision", tk.TclError("editor display failed")),
        ), 1):
            with self.subTest(method=method):
                window.revision_total_var.set(str(index * 10))
                window.revision_reason_var.set("訂正")
                draft = self.revision_input(window)
                with patch.object(owner, method, side_effect=error):
                    window.revision_button.invoke()
                self.assertIn("訂正保存は完了", self.error_text())
                self.assertIn("画面の更新に失敗", window.history_status_var.get())
                self.assertEqual(self.revision_input(window), draft)
                self.assertTrue(window.revision_button.instate(["disabled"]))
                window.revision_reason_var.set("入力変更でも再送不可")
                with patch.object(window.receipt_store, "revise_procurement") as revise:
                    window.revise_procurement()
                    revise.assert_not_called()
                self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), index + 1)
                window.history_refresh_button.invoke()
                self.select_receipt(window, target)
                self.assertEqual(window._revision.revision_no, index)
                self.assertEqual(window.revision_total_var.get(), str(index * 10))
                self.assertFalse(window.revision_button.instate(["disabled"]))

    def test_revision_selection_read_failure_disables_editor_and_allows_read_only_recovery(self):
        window, target = self.revision_window()
        other = next(item for item in window.history_tree.get_children() if item != str(target))
        before = self.receipt_snapshot(window)
        with patch.object(window.procurement_reader, "get_procurement", side_effect=OSError("selection read failed")):
            window.history_tree.selection_set(other)
            self.pump()
        self.assertIsNone(window._revision)
        self.assertTrue(window.revision_button.instate(["disabled"]))
        self.assertIn("selection read failed", self.error_text())
        with patch.object(window.receipt_store, "revise_procurement") as revise:
            window.revise_procurement()
            revise.assert_not_called()
        self.select_receipt(window, target)
        self.assertEqual(self.receipt_snapshot(window), before)

    def test_revision_selection_clear_failure_reports_error_releases_busy_and_allows_recovery(self):
        window, target = self.revision_window()
        other = next(item for item in window.history_tree.get_children() if item != str(target))
        callbacks = []
        self.root.report_callback_exception = lambda *args: callbacks.append(args)
        before = self.receipt_snapshot(window)
        with patch.object(window.revision_total_var, "set", side_effect=tk.TclError("editor clear failed")):
            window.history_tree.selection_set(other)
            self.pump()
        self.assertEqual(callbacks, [])
        self.assertFalse(window._busy)
        self.assertIsNone(window._revision)
        self.assertTrue(window.revision_button.instate(["disabled"]))
        self.assertIn("editor clear failed", self.error_text())
        self.assertTrue(window.load_history())
        self.select_receipt(window, target)
        self.assertEqual(self.receipt_snapshot(window), before)

    def test_revision_page_change_clears_target_and_saves_only_new_page_selection(self):
        store, receipts = self.history_fixture()
        for _ in range(51):
            receipts.receive("A", bottles=1)
        ids = [item.id for item in store.list_stock_history(kind="receipt", limit=100).items]
        window = self.open_window()
        self.show_history(window)
        self.select_receipt(window, ids[0])
        window.revision_total_var.set("10")
        window.history_next_button.invoke()
        self.pump()
        self.assertIsNone(window._revision)
        self.assertTrue(window.revision_button.instate(["disabled"]))
        self.select_receipt(window, ids[-1])
        before = self.receipt_snapshot(window)
        window.revision_total_var.set("20")
        window.revision_button.invoke()
        self.assertEqual(window.history_pager.page_number, 2)
        self.assertEqual(window.history_tree.set(str(ids[-1]), "total"), "20円")
        self.assert_only_procurement_changed(before, self.receipt_snapshot(window), ids[-1])
        window.history_previous_button.invoke()
        self.select_receipt(window, ids[0])
        self.assertEqual(window.revision_total_var.get(), "")
        window.history_refresh_button.invoke()
        self.pump()
        self.assertIsNone(window._revision)

    def test_revision_enter_ime_and_double_click_never_submit_and_numeric_ime_is_restored(self):
        self.root.deiconify()
        window, target = self.revision_window()
        backend = FakeIme()
        window.ime_input.backend = backend
        callbacks = []
        self.root.report_callback_exception = lambda *args: callbacks.append(args)
        escaped = Mock()
        command = self.root.bind_all("<Return>", escaped, add="+")
        self.addCleanup(lambda: self.root is not None and self.root.deletecommand(command))
        window.revision_total_var.set("10")
        window.revision_reason_var.set("日本語の訂正理由")
        before, draft = self.receipt_snapshot(window), self.revision_input(window)
        with patch.object(window.receipt_store, "revise_procurement") as revise:
            for control in (window.revision_total_entry, window.revision_reason_entry,
                            window.revision_supplier_combo, window.revision_button):
                control.focus_force()
                self.pump()
                # Windows Tkの合成KP_Enterはasciicircumになるため、実際のReturnを送る。
                for sequence in ("<Return>", "<KeyRelease-Return>"):
                    for state in (0, 0x20000):
                        control.event_generate(sequence, state=state)
                        self.pump()
            escaped.assert_not_called()
            revise.assert_not_called()
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.revision_input(window), draft)
        window.revision_total_entry.focus_force()
        self.pump()
        window.ime_input.sync()
        self.assertFalse(backend.opened)
        window.revision_reason_entry.focus_force()
        self.pump()
        self.assertTrue(backend.opened)
        self.assertIn(window.revision_total_entry, window.ime_input.entries)
        self.assertNotIn(window.revision_reason_entry, window.ime_input.entries)
        # 実際の二連クリックを発生させ、2回目の保存がないことも確認する。
        for _ in range(2):
            window.revision_button.event_generate("<ButtonPress-1>", x=5, y=5)
            window.revision_button.event_generate("<ButtonRelease-1>", x=5, y=5)
            self.pump()
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)
        self.assertEqual(callbacks, [])
        window.revision_total_entry.focus_force()
        self.pump()
        window.close()
        self.assertTrue(backend.opened)
        window.revise_procurement()
        window.refresh_revision_choices()
        window._history_selected()

    def test_revision_supplier_popdown_refreshes_active_choices_and_enter_selects_without_saving(self):
        self.root.deiconify()
        window, _target = self.revision_window()
        supplier = window.store.add_supplier("新しく登録された仕入先")
        inactive = window.store.add_supplier("無効な候補")
        window.store.deactivate_supplier(inactive.id)
        window.ime_input.backend = FakeIme()
        combo = window.revision_supplier_combo
        before = self.receipt_snapshot(window)
        with patch.object(window.receipt_store, "revise_procurement") as revise:
            combo.focus_force()
            self.pump()
            combo.event_generate("<ButtonPress-1>", x=combo.winfo_width() - 5, y=8)
            combo.event_generate("<ButtonRelease-1>", x=combo.winfo_width() - 5, y=8)
            self.pump()
            popdown = str(combo.tk.call("ttk::combobox::PopdownWindow", str(combo)))
            self.assertTrue(int(combo.tk.call("winfo", "ismapped", popdown)))
            self.assertEqual(combo.cget("values"), ("未指定", f"{supplier.name} [{supplier.id}]"))
            for _ in combo.cget("values"):
                combo.tk.call("event", "generate", popdown + ".f.l", "<KeyPress-Down>")
            combo.tk.call("event", "generate", popdown + ".f.l", "<KeyPress-Return>")
            self.pump()
            self.assertFalse(int(combo.tk.call("winfo", "ismapped", popdown)))
            self.assertEqual(window._revision_suppliers[combo.current()], supplier.id)
            self.assertTrue(window.ime_input.backend.opened)
            revise.assert_not_called()
        self.assertEqual(self.receipt_snapshot(window), before)

    def test_revision_selection_change_before_event_delivery_cannot_update_previous_receipt(self):
        window, target = self.revision_window()
        other = next(item for item in window.history_tree.get_children() if item != str(target))
        window.revision_total_var.set("10")
        before = self.receipt_snapshot(window)
        window.history_tree.selection_set(other)
        with patch.object(window.receipt_store, "revise_procurement") as revise:
            window.revise_procurement()
            revise.assert_not_called()
        self.pump()
        self.assertEqual(window._revision.receipt_movement_id, int(other))
        self.assertEqual(window.revision_total_var.get(), "42")
        self.assertEqual(self.receipt_snapshot(window), before)

    def test_revision_history_read_and_clear_failure_keep_stale_editor_unsavable(self):
        window, target = self.revision_window()
        window.revision_total_var.set("10")
        before, draft = self.receipt_snapshot(window), self.revision_input(window)
        with patch.object(window.history_reader, "list_stock_history", side_effect=OSError("read failed")), \
                patch.object(window.history_tree, "delete", side_effect=tk.TclError("clear failed")):
            self.assertFalse(window.load_history())
        self.assertEqual(self.revision_input(window), draft)
        self.assertTrue(window.revision_button.instate(["disabled"]))
        window.revision_reason_var.set("編集しても失敗状態を解除しない")
        with patch.object(window.receipt_store, "revise_procurement") as revise:
            window.revise_procurement()
            revise.assert_not_called()
        self.assertTrue(window.load_history())
        self.select_receipt(window, target)
        self.assertEqual(window.revision_total_var.get(), "")
        self.assertEqual(self.receipt_snapshot(window), before)

    def test_compact_initial_height_follows_content_on_a_taller_screen(self):
        self.root.deiconify()
        with patch.object(procurement_gui._ProcurementWindow, "winfo_screenheight", return_value=1080):
            window = self.open_window()
        self.assertEqual((window.winfo_width(), window.winfo_height()), window.minsize())
        self.assertEqual(window.winfo_height(), window.winfo_reqheight())
        self.assertEqual(window.tree.winfo_height(), window.tree.winfo_reqheight())
        self.show_history(window)
        self.assertGreaterEqual(window.receipt_frame.winfo_height(), window.receipt_frame.winfo_reqheight())
        self.assertGreaterEqual(window.history_frame.winfo_height(), window.history_frame.winfo_reqheight())
        window.status_var.set("登録しました。")
        self.pump()
        self.assertIn("登録しました。", window.db_label.cget("text"))
        self.assertIn(str(self.database.resolve()), window.db_label.cget("text"))

    def test_compact_one_supplier_two_receipts_show_selected_revision_and_keep_both_tab_inputs(self):
        store, receipts = self.history_fixture()
        with closing(SupplierStore(self.database)) as suppliers:
            supplier = suppliers.add_supplier("仕入先1")
        receipts.receive("A", bottles=1, purchase_total_yen=100)
        receipts.receive("B", bottles=2, purchase_total_yen=1500)
        target = store.list_stock_history(kind="receipt").items[0].id
        self.root.deiconify()
        window = self.open_window("A")
        self.fill_receipt(window, cases="3", units="4", total="00500")
        window.receipt_supplier_combo.current(window._receipt_suppliers.index(supplier))
        window.name_var.set("仕入先の登録入力中")
        before, before_bytes = self.receipt_snapshot(window), self.database.read_bytes()
        size = (window.winfo_width(), window.winfo_height())
        self.show_history(window)
        self.select_receipt(window, target)
        self.assertEqual(target, 2)
        self.assertEqual(window._revision.revision_no, 0)
        self.assertEqual(window.revision_supplier_combo.get(), "未指定")
        self.assertEqual(window.revision_total_var.get(), "1500")
        self.assertEqual(len(self.rows(window)), 1)
        self.assertEqual(len(self.history_rows(window)), 2)
        self.assertEqual(window.tree.winfo_height(), window.tree.winfo_reqheight())
        self.assertEqual(window.history_tree.winfo_height(), window.history_tree.winfo_reqheight())
        self.assertEqual(window.history_frame.grid_slaves(row=4), [])
        window.revision_reason_var.set("訂正入力中")
        drafts = (self.receipt_input(window), self.revision_input(window), window.name_var.get())
        with patch.object(window.receipt_store, "receive") as receive, \
                patch.object(window.receipt_store, "revise_procurement") as revise:
            for frame in (window.receipt_frame, window.history_frame) * 2:
                window.tabs.select(frame)
                self.pump()
                self.assertEqual((window.winfo_width(), window.winfo_height()), size)
                self.assertGreaterEqual(frame.winfo_height(), frame.winfo_reqheight())
                self.assertEqual((self.receipt_input(window), self.revision_input(window), window.name_var.get()), drafts)
            receive.assert_not_called()
            revise.assert_not_called()
        self.assertEqual(self.receipt_snapshot(window), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)

    def test_compact_resize_with_multiple_suppliers_keeps_selected_revision_drafts_and_all_buttons(self):
        self.root.deiconify()
        window, target = self.revision_window(purchase_total_yen=1500)
        for index in range(12):
            window.store.add_supplier(f"複数仕入先{index:02d}")
        window._refresh_suppliers()
        self.fill_receipt(window, cases="2", units="5", total="02000")
        window.revision_total_var.set("1600")
        window.revision_reason_var.set("訂正入力を保持")
        drafts = (self.receipt_input(window), self.revision_input(window))
        before = self.receipt_snapshot(window)
        minimum = window.minsize()
        initial_tree_heights = (window.tree.winfo_height(), window.history_tree.winfo_height())
        for width, height in ((minimum[0] + 100, minimum[1] + 120), (minimum[0], minimum[1]),
                              (minimum[0] - 100, minimum[1] - 100)):
            window.geometry(f"{width}x{height}")
            self.pump()
            self.assertEqual((window.winfo_width(), window.winfo_height()),
                             (max(width, minimum[0]), max(height, minimum[1])))
            if height > minimum[1]:
                self.assertGreater(window.tree.winfo_height(), initial_tree_heights[0])
                self.assertGreater(window.history_tree.winfo_height(), initial_tree_heights[1])
            for frame, controls in (
                (window.receipt_frame, (window.receipt_cases_entry, window.receipt_units_entry,
                                       window.receipt_supplier_combo, window.receipt_total_entry, window.receipt_button)),
                (window.history_frame, (window.history_tree, window.revision_supplier_combo, window.revision_total_entry,
                                       window.revision_reason_entry, window.revision_button, window.history_refresh_button,
                                       window.history_previous_button, window.history_next_button)),
            ):
                window.tabs.select(frame)
                self.pump()
                for control in (*controls, window.save_button, window.close_button, window.rename_button,
                                window.deactivate_button, window.reactivate_button):
                    self.assertTrue(control.winfo_viewable())
                    self.assertGreaterEqual(control.winfo_rootx(), window.winfo_rootx())
                    self.assertGreaterEqual(control.winfo_rooty(), window.winfo_rooty())
                    self.assertLessEqual(control.winfo_rootx() + control.winfo_width(),
                                         window.winfo_rootx() + window.winfo_width())
                    self.assertLessEqual(control.winfo_rooty() + control.winfo_height(),
                                         window.winfo_rooty() + window.winfo_height())
                self.assertEqual((self.receipt_input(window), self.revision_input(window)), drafts)
                self.assertEqual(window.history_tree.selection(), (str(target),))
        self.assertLess(window.tree.yview()[1], 1)
        window.tree.yview_moveto(1)
        self.pump()
        self.assertEqual(window.tree.yview()[1], 1)
        self.assertEqual(self.receipt_snapshot(window), before)

    def test_compact_status_and_error_messages_remain_visible_without_a_blank_footer_row(self):
        self.root.deiconify()
        window, _target = self.revision_window()
        window.revision_total_var.set("100")
        before, draft = self.receipt_snapshot(window), self.revision_input(window)
        with patch.object(window.receipt_store, "revise_procurement",
                          side_effect=schema.DatabaseBusyError(schema.DB_BUSY_MESSAGE)) as revise:
            window.revision_button.invoke()
            revise.assert_called_once()
        self.pump()
        self.assertIn(schema.DB_BUSY_MESSAGE, self.error_text())
        self.assertEqual(window.db_label.cget("text").count(schema.DB_BUSY_MESSAGE), 1)
        self.assertIn(str(self.database.resolve()), window.db_label.cget("text"))
        self.assertEqual(window.history_frame.grid_slaves(row=4), [])
        for control in (window.db_label, window.revision_supplier_combo, window.revision_total_entry,
                        window.revision_reason_entry, window.revision_button, window.history_refresh_button,
                        window.history_previous_button, window.history_next_button, window.close_button):
            self.assertTrue(control.winfo_viewable())
            self.assertLessEqual(control.winfo_rootx() + control.winfo_width(),
                                 window.winfo_rootx() + window.winfo_width())
            self.assertLessEqual(control.winfo_rooty() + control.winfo_height(),
                                 window.winfo_rooty() + window.winfo_height())
        self.assertEqual(self.revision_input(window), draft)
        self.assertEqual(self.receipt_snapshot(window), before)


    def test_revision_error_recovery_replaces_rendered_error_and_appends_only_target_revision(self):
        window, target = self.revision_window(purchase_total_yen=1500)
        before, before_bytes = self.receipt_snapshot(window), self.database.read_bytes()
        window.revision_total_var.set("1600")
        for _ in range(2):
            window.revision_button.invoke()
            self.pump()
            error = self.error_text()
            self.assertEqual(error, "仕入情報を訂正するには、訂正理由を入力してください。")
            self.assertEqual(window.history_status_var.get(), error)
            self.assertEqual(window.db_label.cget("text").count(error), 1)
            self.assertEqual(self.receipt_snapshot(window), before)
            self.assertEqual(self.database.read_bytes(), before_bytes)
        window.revision_reason_var.set("伝票確認")
        window.revision_button.invoke()
        self.pump()
        expected = f"入荷ID {target} の仕入情報を訂正しました（版 1）。"
        self.assertEqual(window.db_label.cget("text"), f"接続先DB：{self.database.resolve()}\n{expected}")
        self.assertEqual(window.status_var.get(), "")
        self.assertEqual(window.history_status_var.get(), expected)
        self.assertNotIn(error, window.db_label.cget("text"))
        self.assert_only_procurement_changed(before, self.receipt_snapshot(window), target)
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)
        window.revision_button.invoke()
        window.revise_procurement()
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)
        for frame in (window.receipt_frame, window.history_frame):
            window.tabs.select(frame)
            self.pump()
            self.assertEqual(window.history_status_var.get(), expected)
        window.history_refresh_button.invoke()
        self.select_receipt(window, target)
        self.assertEqual(window.revision_total_var.get(), "1600")
        self.assertEqual(window._revision.revision_no, 1)
        self.assertNotIn(error, window.db_label.cget("text"))

    def test_revision_error_does_not_follow_another_history_selection(self):
        window, target = self.revision_window(purchase_total_yen=100)
        window.revision_total_var.set("200")
        window.revision_button.invoke()
        error = self.error_text()
        other = next(item for item in window.history_tree.get_children() if item != str(target))
        self.select_receipt(window, int(other))
        self.assertEqual(window.revision_total_var.get(), "42")
        self.assertEqual(window.history_status_var.get(), "")
        self.assertEqual(window.status_var.get(), "")
        self.assertNotIn(error, window.db_label.cget("text"))

    def test_history_read_recovery_clears_only_history_error_and_preserves_supplier_error(self):
        window, _target = self.revision_window()
        window.save_button.invoke()  # 空の仕入先名による、別機能の正当なエラー。
        supplier_error = window.status_var.get()
        self.assertIn("仕入先", supplier_error)
        for reader, method in ((window.history_reader, "list_stock_history"),
                               (window.procurement_reader, "get_procurement")):
            with self.subTest(method=method):
                with patch.object(reader, method, side_effect=OSError("history read failed")):
                    window.history_refresh_button.invoke()
                history_error = window.history_status_var.get()
                self.assertIn("取得・表示できません", history_error)
                self.assertIn("history read failed", self.error_text())
                self.assertEqual(window.status_var.get(), supplier_error)
                self.assertIn(history_error, window.db_label.cget("text"))
                window.history_refresh_button.invoke()
                self.pump()
                self.assertEqual(window.history_status_var.get(), "")
                self.assertEqual(window.status_var.get(), supplier_error)
                self.assertIn(supplier_error, window.db_label.cget("text"))
                self.assertNotIn(history_error, window.db_label.cget("text"))

    def test_revision_selection_and_choice_errors_recover_without_overwriting_common_notification(self):
        window, target = self.revision_window()
        window.name_var.set("通知を保持する仕入先")
        window.save_button.invoke()
        common_notice = window.status_var.get()
        self.assertIn("登録しました", common_notice)
        other = next(item for item in window.history_tree.get_children() if item != str(target))
        with patch.object(window.procurement_reader, "get_procurement", side_effect=OSError("selection failed")):
            window.history_tree.selection_set(other)
            self.pump()
        self.assertIn("selection failed", self.error_text())
        self.assertIn("取得・表示できません", window.history_status_var.get())
        self.assertEqual(window.status_var.get(), common_notice)
        self.select_receipt(window, target)
        self.assertEqual(window.history_status_var.get(), "")
        self.assertNotIn("selection failed", window.db_label.cget("text"))
        with patch.object(window.store, "list_suppliers", side_effect=OSError("choices failed")):
            window.refresh_revision_choices()
        self.assertEqual(window.history_status_var.get(), "choices failed")
        self.assertIn("choices failed", self.error_text())
        self.assertEqual(window.status_var.get(), common_notice)
        window.refresh_revision_choices()
        self.assertEqual(window.history_status_var.get(), "")
        self.assertEqual(window.status_var.get(), common_notice)
        self.assertIn(common_notice, window.db_label.cget("text"))
        self.assertNotIn("choices failed", window.db_label.cget("text"))

    def test_revision_post_save_display_error_is_replaced_after_read_recovery_without_resaving(self):
        window, target = self.revision_window()
        before = self.receipt_snapshot(window)
        window.revision_total_var.set("10")
        with patch.object(window.history_tree, "set", side_effect=tk.TclError("row display failed")):
            window.revision_button.invoke()
        self.assertIn("訂正保存は完了", self.error_text())
        self.assertIn("画面の更新に失敗", window.history_status_var.get())
        self.assertEqual(window.status_var.get(), "")
        self.assertIn(window.history_status_var.get(), window.db_label.cget("text"))
        with patch.object(window.receipt_store, "revise_procurement") as revise:
            window.revise_procurement()
            revise.assert_not_called()
        window.history_refresh_button.invoke()
        self.select_receipt(window, target)
        self.assertEqual(window.revision_total_var.get(), "10")
        self.assertNotIn("画面の更新に失敗", window.db_label.cget("text"))
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)
        self.assert_only_procurement_changed(before, self.receipt_snapshot(window), target)

    def test_revision_unknown_save_result_notifies_once_and_read_recovery_does_not_allow_replay(self):
        window, target = self.revision_window()
        window.revision_total_var.set("10")
        original = window.receipt_store.revise_procurement

        def lose_response(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("saved response lost")

        with patch.object(window.receipt_store, "revise_procurement", side_effect=lose_response) as revise:
            window.revision_button.invoke()
            error = self.error_text().replace("\n", " ")
            self.assertIn("保存結果を確認できません", error)
            self.assertEqual(window.history_status_var.get(), error)
            self.assertEqual(window.status_var.get(), "")
            self.assertEqual(window.db_label.cget("text").count(error), 1)
            window.history_refresh_button.invoke()
            self.select_receipt(window, target)
            window.revision_reason_var.set("再送不可")
            window.revise_procurement()
            revise.assert_called_once()
        self.assertTrue(window._blocked)
        self.assertTrue(window.revision_button.instate(["disabled"]))
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)

    def test_common_supplier_and_receipt_notifications_keep_their_rendered_messages(self):
        window = self.receipt_window()

        def assert_common_notice(fragment):
            notice = window.status_var.get()
            self.assertIn(fragment, notice)
            self.assertEqual(window.history_status_var.get(), "")
            self.assertEqual(window.db_label.cget("text"), f"接続先DB：{self.database.resolve()}\n{notice}")

        window.save_button.invoke()
        assert_common_notice("仕入先")
        self.assertIn(window.status_var.get(), self.error_text())
        window.name_var.set("登録先")
        window.save_button.invoke()
        assert_common_notice("登録しました")
        supplier = window.store.list_suppliers()[0]
        window.tree.selection_set(str(supplier.id))
        with patch("procurement_gui.simpledialog.askstring", return_value="名称変更先"):
            window.rename_button.invoke()
        assert_common_notice("名称変更しました")
        window.receipt_supplier_combo.current(1)
        window.tree.selection_set(str(supplier.id))
        with patch("procurement_gui.messagebox.askyesno", return_value=True):
            window.deactivate_button.invoke()
        assert_common_notice("無効化しました")
        before = self.receipt_snapshot(window)
        window.receipt_button.invoke()
        assert_common_notice("有効な仕入先か「未指定」を選択")
        self.assertEqual(self.receipt_snapshot(window), before)
        window.tree.selection_set(str(supplier.id))
        window.reactivate_button.invoke()
        assert_common_notice("再有効化しました")
        self.assertEqual(window.receipt_supplier_combo.current(), -1)
        window.receipt_supplier_combo.current(0)
        window.receipt_total_var.set("-1")
        before = self.receipt_snapshot(window)
        window.receipt_button.invoke()
        assert_common_notice("0〜9,999,999円")
        self.assertEqual(self.receipt_snapshot(window), before)
        window.receipt_total_var.set("0")
        window.receipt_button.invoke()
        assert_common_notice("入荷を登録しました。在庫：8個")
        self.assertEqual(window.receipt_store.get_product("A").stock, 8)
        self.root.refresh_after_stock_change.assert_called_once()


    def test_revision_required_reason_is_japanese_in_dialog_and_label_without_bypassing_api(self):
        window, target = self.revision_window(purchase_total_yen=1600)
        before, before_bytes = self.receipt_snapshot(window), self.database.read_bytes()
        window.revision_total_var.set("1700")
        original = window.receipt_store.revise_procurement
        errors = []

        def observe(*args, **kwargs):
            try:
                return original(*args, **kwargs)
            except procurement_gui.ValidationError as exc:
                errors.append(exc)
                raise

        with patch.object(window.receipt_store, "revise_procurement", side_effect=observe) as revise:
            window.revision_button.invoke()
            revise.assert_called_once_with(target, expected_revision_no=0, supplier_id=None,
                                           purchase_total_yen=1700, reason="")
            self.assertEqual(len(errors), 1)
            self.assertIs(type(errors[0]), procurement_gui.ValidationError)
            self.assertIsInstance(errors[0].__cause__, sqlite3.IntegrityError)
            self.assertEqual(str(errors[0]), "procurement correction requires a reason")
            self.assertEqual(self.receipt_snapshot(window), before)
            self.assertEqual(self.database.read_bytes(), before_bytes)
            expected = "仕入情報を訂正するには、訂正理由を入力してください。"
            self.assertEqual(self.showerror.call_args.args, ("仕入情報訂正エラー", expected))
            self.assertIs(self.showerror.call_args.kwargs["parent"], window)
            self.assertEqual(window.history_status_var.get(), expected)
            self.assertEqual(window.db_label.cget("text").count(expected), 1)
            self.assertNotIn(str(errors[0]), window.db_label.cget("text"))
            self.assertEqual(window.status_var.get(), "")
            window.revision_reason_var.set("伝票確認")
            window.revision_button.invoke()
            self.assertEqual(revise.call_count, 2)
        success = f"入荷ID {target} の仕入情報を訂正しました（版 1）。"
        self.assertEqual(window.db_label.cget("text"), f"接続先DB：{self.database.resolve()}\n{success}")
        self.assertNotIn(expected, window.db_label.cget("text"))
        self.assert_only_procurement_changed(before, self.receipt_snapshot(window), target)
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)
        window.revision_button.invoke()
        window.revise_procurement()
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)
        for frame in (window.receipt_frame, window.history_frame):
            window.tabs.select(frame)
            self.pump()
            self.assertEqual(window.history_status_var.get(), success)
        window.history_refresh_button.invoke()
        self.select_receipt(window, target)
        self.assertEqual(window.revision_total_var.get(), "1700")
        self.assertNotIn(expected, window.db_label.cget("text"))

    def test_revision_reason_constraints_display_japanese_and_preserve_database(self):
        window, target = self.revision_window(purchase_total_yen=100)
        window.revision_total_var.set("200")
        for reason, expected in (
            ("あ" * 201, "訂正理由はNUL・改行を含まない1〜200文字で入力してください。"),
            ("確認\0訂正", "訂正理由はNUL・改行を含まない1〜200文字で入力してください。"),
            ("確認\n訂正", "訂正理由は改行を含まない文字列で指定してください。"),
            (" \u3000 ", "仕入情報を訂正するには、訂正理由を入力してください。"),
        ):
            with self.subTest(reason=repr(reason)):
                window.revision_reason_var.set(reason)
                before, before_bytes = self.receipt_snapshot(window), self.database.read_bytes()
                draft = self.revision_input(window)
                with patch.object(window.receipt_store, "revise_procurement",
                                  wraps=window.receipt_store.revise_procurement) as revise:
                    window.revision_button.invoke()
                    revise.assert_called_once_with(target, expected_revision_no=0, supplier_id=None,
                                                   purchase_total_yen=200, reason=reason)
                self.assertEqual(self.error_text(), expected)
                self.assertEqual(window.history_status_var.get(), expected)
                self.assertIn(expected, window.db_label.cget("text"))
                self.assertNotIn("CHECK constraint failed", window.db_label.cget("text"))
                self.assertEqual(self.receipt_snapshot(window), before)
                self.assertEqual(self.database.read_bytes(), before_bytes)
                self.assertEqual(self.revision_input(window), draft)
        window.revision_reason_var.set("あ" * 200)
        window.revision_button.invoke()
        self.assertEqual(window._revision.reason, "あ" * 200)
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)

    def test_revision_other_business_errors_keep_japanese_messages_and_original_rejection_types(self):
        window, target = self.revision_window(purchase_total_yen=1600)
        original = window.receipt_store.revise_procurement
        errors = []

        def observe(*args, **kwargs):
            try:
                return original(*args, **kwargs)
            except procurement_gui.ValidationError as exc:
                errors.append(exc)
                raise

        def assert_rejected(expected, error_type=procurement_gui.ValidationError):
            before, before_bytes = self.receipt_snapshot(window), self.database.read_bytes()
            with patch.object(window.receipt_store, "revise_procurement", side_effect=observe) as revise:
                window.revision_button.invoke()
                revise.assert_called_once()
            self.assertIs(type(errors[-1]), error_type)
            self.assertIn(expected, self.error_text())
            self.assertIn(expected, window.history_status_var.get())
            self.assertIn(expected, window.db_label.cget("text"))
            self.assertEqual(window.status_var.get(), "")
            self.assertEqual(self.receipt_snapshot(window), before)
            self.assertEqual(self.database.read_bytes(), before_bytes)

        window.revision_total_var.set("10000000")
        assert_rejected("税込仕入合計金額は0〜9,999,999円の整数で指定してください。")
        supplier = window.store.add_supplier("保存前に失効する候補")
        window.refresh_revision_choices()
        window.revision_supplier_combo.current(window._revision_suppliers.index(supplier.id))
        window.store.deactivate_supplier(supplier.id)
        window.revision_total_var.set("1700")
        window.revision_reason_var.set("伝票確認")
        assert_rejected("有効な仕入先が見つかりません。")
        window.revision_supplier_combo.current(0)
        with closing(ReceiptStore(self.database)) as concurrent:
            concurrent.revise_procurement(target, expected_revision_no=0,
                                          purchase_total_yen=1650, reason="別の画面からの訂正")
        assert_rejected("仕入情報が更新されています。最新の版を確認してください。",
                        procurement_gui.ConflictError)
        self.assertTrue(window.revision_button.instate(["disabled"]))
        window.history_refresh_button.invoke()
        self.select_receipt(window, target)
        with closing(InventoryStore(self.database)) as inventory:
            inventory.cancel_receipt(target)
        window.revision_total_var.set("1700")
        window.revision_reason_var.set("伝票確認")
        assert_rejected("取消済みの入荷は訂正できません。")
        self.assertEqual(len(window.procurement_reader.list_procurement_history(target)), 2)


if __name__ == "__main__":
    unittest.main()
