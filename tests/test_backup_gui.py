"""バックアップ画面・起動終了を、明示的一時DBと実SQLiteバックアップで検証する。"""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import InventoryApp
from backup import BackupManager
from inventory import InventoryStore


WORKSPACE = Path(__file__).resolve().parents[1]


class BackupGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-backup-gui-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        (self.directory / "data").mkdir()
        self.database = self.directory / "data" / "explicit.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("P", "確認用テープ", 6, 2)
        self.store.receive("P", 0, 20)
        self.manager = BackupManager(self.database, backup_root=self.directory / "backups",
                                     state_root=self.directory / "state")
        self.real_run = self.manager.run
        run_patch = patch.object(self.manager, "run", wraps=self.real_run)
        self.run = run_patch.start()
        self.addCleanup(run_patch.stop)
        for name in ("showerror", "showinfo", "showwarning"):
            popup_patch = patch(f"app.messagebox.{name}")
            setattr(self, name, popup_patch.start())
            self.addCleanup(popup_patch.stop)
        try:
            self.app = InventoryApp(self.store, backup_manager=self.manager)
        except tk.TclError as exc:
            if "no display name" in str(exc).lower() or "connect to display" in str(exc).lower():
                self.skipTest(f"Tk display unavailable: {exc}")
            raise
        self.addCleanup(self.destroy_app)
        self.pump()  # 隔離デスクトップで初回描画を完了させる。
        self.app.withdraw()
        self.assertFalse(self.showwarning.called, self.app.backup_status_var.get())
        self.app.refresh_products(preferred_code="P")
        self.pump()

    def destroy_app(self):
        try:
            self.app.destroy()
        except tk.TclError:
            pass

    def pump(self):
        self.app.update_idletasks()
        self.app.update()

    def state(self):
        return (self.store.list_products(), self.store.list_product_history().items,
                self.store.list_stock_history().items)

    @staticmethod
    def failure(message="バックアップの作成に失敗しました。", *, state_warning=False):
        return SimpleNamespace(success=state_warning, stage="state" if state_warning else "create",
                               message=message, path=None, created_at=None, skipped=False,
                               state_error=message if state_warning else None)

    def test_constructor_without_manager_never_starts_backup(self):
        self.destroy_app()
        self.run.reset_mock()
        self.app = InventoryApp(self.store)
        self.app.withdraw()
        self.pump()
        self.run.assert_not_called()
        self.assertTrue(self.app.backup_button.instate(["disabled"]))

    def test_startup_creates_verified_backup_without_business_data_changes(self):
        self.run.assert_called_once_with(manual=False, trigger="startup")
        files = list((self.directory / "backups").rglob("*.sqlite3"))
        self.assertEqual(len(files), 1)
        before = self.state()
        with closing(sqlite3.connect(f"{files[0].as_uri()}?mode=ro", uri=True)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("SELECT stock FROM products WHERE code='P'").fetchone()[0], 20)
            self.assertEqual(connection.execute("SELECT count(*) FROM stock_movements").fetchone()[0], 1)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.app.backup_status_var.get(), self.manager.describe_status())
        self.showerror.assert_not_called()
        self.showwarning.assert_not_called()

    def test_manual_backup_always_creates_file_and_displays_time_and_path(self):
        before = self.state()
        self.app.backup_button.invoke()
        self.pump()
        self.run.assert_called_with(manual=True, trigger="manual")
        self.assertEqual(len(list((self.directory / "backups").rglob("*.sqlite3"))), 2)
        self.assertEqual(self.state(), before)
        self.showinfo.assert_called_once()
        text = self.showinfo.call_args.args[1]
        self.assertIn("保存先：", text)
        self.assertIn("作成日時：", text)
        self.assertIn(str(self.directory / "backups"), text)

    def test_manual_reentrant_invocations_do_not_start_multiple_backups(self):
        self.run.reset_mock()

        def saving(**kwargs):
            self.app.manual_backup()
            self.app.backup_button.invoke()
            self.assertTrue(self.app.backup_button.instate(["disabled"]))
            return self.real_run(**kwargs)

        self.run.side_effect = saving
        self.showinfo.side_effect = lambda *_args, **_kwargs: self.app.manual_backup()
        self.app.manual_backup()
        self.run.assert_called_once_with(manual=True, trigger="manual")
        self.assertFalse(self.app.backup_button.instate(["disabled"]))

    def test_backup_blocks_main_history_cancellation_and_adjustment_writes(self):
        history = self.app.open_history("stock")
        history.tree.selection_set(history.tree.get_children()[0])
        adjustment = self.app.open_adjustment()
        adjustment.quantity_var.set("3")
        adjustment.reason_var.set("棚卸差異")
        self.app.receive_cases_var.set("1")
        self.app.ship_quantity_var.set("1")
        before = self.state()

        def saving(**kwargs):
            self.app.save_product()
            self.app.receive_stock()
            self.app.ship_stock()
            history.cancel_selected()
            adjustment.save_adjustment()
            self.app.request_close()
            self.assertIsNone(self.app.open_history("product"))
            self.assertEqual(self.state(), before)
            return self.real_run(**kwargs)

        self.run.side_effect = saving
        self.app.manual_backup()
        self.assertEqual(self.state(), before)
        self.assertTrue(self.app.winfo_exists())

    def test_manual_failure_warns_without_marking_business_operation_failed(self):
        before = self.state()
        self.run.side_effect = lambda **_kwargs: self.failure()
        self.app.manual_backup()
        self.showerror.assert_called_once()
        self.assertEqual(self.showerror.call_args.args[0], "バックアップ作成失敗")
        self.showinfo.assert_not_called()
        self.assertEqual(self.state(), before)
        self.assertFalse(self.app.save_button.instate(["disabled"]))

    def test_startup_failure_and_state_warning_are_explicit_warnings(self):
        before = self.state()
        for result in (self.failure(), self.failure("状態記録に失敗しました。", state_warning=True)):
            with self.subTest(result=result):
                self.run.side_effect = lambda **_kwargs: result
                self.app.startup_backup()
                self.assertEqual(self.showwarning.call_args.args[1], result.message)
                self.assertEqual(self.state(), before)
        self.showinfo.assert_not_called()

    def test_shutdown_runs_automatic_backup_after_data_change(self):
        self.store.receive("P", 0, 1)
        self.run.reset_mock()
        with patch.object(self.app, "_ask_shutdown_retry", side_effect=AssertionError("正常な終了バックアップが失敗")):
            self.app.request_close()
        self.run.assert_called_once_with(manual=False, trigger="shutdown")
        files = list((self.directory / "backups").rglob("*.sqlite3"))
        self.assertEqual(len(files), 2)
        stocks = []
        for path in files:
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
                stocks.append(connection.execute("SELECT stock FROM products WHERE code='P'").fetchone()[0])
        self.assertEqual(sorted(stocks), [20, 21])

    def test_shutdown_failure_can_retry_and_successfully_finish(self):
        self.run.reset_mock()
        results = iter((self.failure(), None))

        def retry(**kwargs):
            result = next(results)
            return result if result is not None else self.real_run(**kwargs)

        self.run.side_effect = retry
        with patch.object(self.app, "_ask_shutdown_retry", side_effect=[True, False]) as ask:
            self.app.request_close()
        self.assertEqual(self.run.call_count, 2)
        ask.assert_called_once()

    def test_shutdown_failure_can_close_without_resending_saved_receipt(self):
        self.store.receive("P", 0, 1)
        before = self.state()
        self.run.side_effect = lambda **_kwargs: self.failure()
        with patch.object(self.app, "_ask_shutdown_retry", return_value=False) as ask:
            self.app.request_close()
        ask.assert_called_once()
        self.assertEqual(self.state(), before)

    def test_shutdown_does_not_access_obsolete_secondary_attribute(self):
        secondary = self.directory / "unavailable-external-drive"
        secondary.write_text("keep", encoding="utf-8")
        self.manager.secondary_root = secondary
        with patch.object(self.app, "_ask_shutdown_retry") as ask:
            self.app.request_close()
        ask.assert_not_called()
        self.assertEqual(secondary.read_text(encoding="utf-8"), "keep")
        self.assertEqual(len(list((self.directory / "backups").rglob("*.sqlite3"))), 1)

    def test_backup_during_stock_operation_is_refused(self):
        self.run.reset_mock()
        self.assertTrue(self.app.begin_stock_operation())
        try:
            self.app.manual_backup()
            self.app.request_close()
            self.run.assert_not_called()
        finally:
            self.app.end_stock_operation()

    def test_backup_button_enter_never_creates_backup_or_reaches_global_binding(self):
        self.app.deiconify()
        self.app.backup_button.focus_force()
        self.pump()
        self.run.reset_mock()
        escaped = []
        sequences = ("<Return>", "<KeyRelease-Return>", "<KP_Enter>", "<KeyRelease-KP_Enter>")
        for sequence in sequences:
            self.app.bind_all(sequence, lambda _event: escaped.append(True))
        try:
            for sequence in sequences[:2]:
                self.app.backup_button.event_generate(sequence)
                self.pump()
            self.run.assert_not_called()
            self.assertEqual(escaped, [])
        finally:
            for sequence in sequences:
                self.app.unbind_all(sequence)

    def test_shutdown_dialog_enter_cannot_choose_unprotected_exit(self):
        self.app.deiconify()
        inspected = []

        def inspect():
            dialog = next(child for child in self.app.winfo_children() if isinstance(child, tk.Toplevel))
            buttons = []

            def collect(widget):
                for child in widget.winfo_children():
                    if child.winfo_class() == "TButton":
                        buttons.append(child)
                    collect(child)

            collect(dialog)
            close = next(button for button in buttons if button.cget("text") == "そのまま終了")
            close.focus_force()
            close.event_generate("<Return>")
            close.event_generate("<KeyRelease-Return>")
            self.app.update_idletasks()
            inspected.append(dialog.winfo_exists())
            close.invoke()

        self.app.after(30, inspect)
        self.assertFalse(self.app._ask_shutdown_retry("バックアップに失敗しました。"))
        self.assertEqual(inspected, [1])


if __name__ == "__main__":
    unittest.main()
