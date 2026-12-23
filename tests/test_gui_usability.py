"""Seven GUI changes: real temporary SQLite data and actual widget state/scrolling."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
from pathlib import Path
import sqlite3
import tempfile
import tkinter as tk
from tkinter import font, ttk
import unittest
from unittest.mock import patch

import app
from tests.legacy_products import seed_legacy_product
from csv_import import read_product_csv
from history_view import reason_label, stock_details, stock_row
from inventory import InventoryStore, MAX_INTEGER, ValidationError, validate_new_product_code


WORKSPACE = Path(__file__).resolve().parents[1]


class UsabilityDataTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-usability-data-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "new.sqlite3"
        self.store = InventoryStore(self.path)
        self.addCleanup(self.store.close)
        seed_legacy_product(self.store, "NOTE-001", "既存商品", 6, 1)

    def snapshot(self):
        return tuple(tuple(tuple(row) for row in self.store._connection.execute(
            f"SELECT * FROM {table} ORDER BY 1")) for table in
            ("products", "product_revisions", "stock_movements", "sqlite_sequence"))

    def test_new_codes_preserve_case_and_zeroes(self):
        for code in ("0001", "AbC123", "abc123", "0"):
            self.assertEqual(validate_new_product_code(code), code)

    def test_new_codes_reject_symbols_whitespace_and_unicode(self):
        for code in ("", "A-B", "A_B", " A", "A ", "A B", "Ａ１", "日本", "A\n", "A\t", None):
            with self.subTest(code=code), self.assertRaises(ValidationError):
                validate_new_product_code(code)

    def test_csv_codes_use_same_rule_before_normalization(self):
        path = self.directory / "input.csv"
        for code in ("A-B", "A_B", " A", "A ", "A B", "Ａ１", "日本", "A!"):
            with self.subTest(code=code):
                path.write_text("商品コード,商品名,ケース入数,発注点,初期在庫数\n"
                                f"GOOD,商品,1,0,0\n{code},商品,1,0,0\n", encoding="utf-8")
                with self.assertRaisesRegex(ValidationError, "3行目.*商品コード"):
                    read_product_csv(path)
        self.assertEqual(len(self.store.list_products()), 1)

    def test_csv_case_zeroes_and_zero_opening_survive_reopen(self):
        path = self.directory / "valid.csv"
        path.write_text("商品コード,商品名,ケース入数,発注点,初期在庫数\n"
                        "001a,商品,1,0,0\n001A,商品,1,0,1\n", encoding="utf-8")
        self.store.import_products(read_product_csv(path))
        other = InventoryStore(self.path)
        self.addCleanup(other.close)
        for code, stock in (("001a", 0), ("001A", 1)):
            movement = other.list_stock_history(product_code=code).items[0]
            self.assertEqual((movement.kind, movement.quantity_delta), ("opening", stock))
            self.assertEqual(stock_row(movement)[4], "初期在庫")
            self.assertEqual(dict(stock_details(other.get_stock_history(movement.id)))["履歴種別"], "初期在庫")

    def test_legacy_code_apis_and_history_remain_usable(self):
        self.store.update_product("NOTE-001", "更新", 12, 2)
        self.store.receive("NOTE-001", 1, 0)
        receipt = self.store.list_stock_history().items[0]
        self.store.ship("NOTE-001", 2)
        self.store.cancel_shipment(self.store.list_stock_history().items[0].id)
        self.store.cancel_receipt(receipt.id)
        self.assertEqual(self.store.get_product("NOTE-001").stock, 0)
        self.assertEqual(len(self.store.list_stock_history(product_code="NOTE-001").items), 4)

    def test_other_reason_is_persisted_and_full_colons_are_restored(self):
        body = "棚卸：破損:確認" + "紙" * 188
        self.store.adjust_stock("NOTE-001", 3, "OTHER", reason_text="  " + body + "  ", expected_stock=0)
        other = InventoryStore(self.path)
        self.addCleanup(other.close)
        movement = other.list_stock_history().items[0]
        self.assertEqual(movement.reason, "OTHER:" + body)
        self.assertEqual(dict(stock_details(other.get_stock_history(movement.id)))["在庫調整理由"],
                         "その他：" + body)

    def test_reason_length_boundaries_and_whitespace(self):
        for text in ("紙", "紙" * 200):
            self.store.adjust_stock("NOTE-001", 1, "OTHER", reason_text=text)
            self.assertEqual(self.store.list_stock_history().items[0].reason, "OTHER:" + text)
        before = self.snapshot()
        for text in ("", " 　", "紙" * 201, "a\nb", "a\rb", "a\tb", "a\x00b", "a\x7fb",
                     "a\u2028b", "a\u2029b", "a\u200bb", "a\ud800b", 123):
            with self.subTest(text=repr(text)), self.assertRaises(ValidationError):
                self.store.adjust_stock("NOTE-001", 1, "OTHER", reason_text=text)
            self.assertEqual(self.snapshot(), before)

    def test_non_other_text_is_rejected_without_mutation(self):
        before = self.snapshot()
        for code in ("INVENTORY_COUNT", "DAMAGE", "DISPOSAL"):
            for text in ("理由", ""):
                with self.subTest(code=code, text=text), self.assertRaises(ValidationError):
                    self.store.adjust_stock("NOTE-001", 1, code, reason_text=text)
                self.assertEqual(self.snapshot(), before)

    def test_legacy_reason_calls_and_unknown_display_are_preserved(self):
        for code, label in (("OTHER", "その他"), ("DAMAGE", "破損"),
                            ("DISPOSAL", "廃棄"), ("INVENTORY_COUNT", "棚卸差異")):
            self.store.adjust_stock("NOTE-001", 1, code)
            self.assertEqual(self.store.list_stock_history().items[0].reason, code)
            self.assertEqual(reason_label(code), label)
        self.assertEqual(reason_label("FUTURE:abc"), "FUTURE:abc")

    def test_migration_description_is_display_only_and_free_text_is_unchanged(self):
        self.assertEqual(reason_label("履歴導入時の期首在庫"), "履歴導入時の初期在庫")
        body = "履歴導入時の期首在庫"
        self.store.adjust_stock("NOTE-001", 1, "OTHER", reason_text=body)
        self.assertEqual(self.store.list_stock_history().items[0].reason, "OTHER:" + body)
        self.assertEqual(reason_label("OTHER:" + body), "その他：" + body)

    def test_reason_history_failure_rolls_back_stock_and_sequence(self):
        self.store._connection.execute("""CREATE TRIGGER reject_reason BEFORE INSERT ON stock_movements
            BEGIN SELECT RAISE(ABORT, 'injected'); END""")
        before = self.snapshot()
        with self.assertRaises(sqlite3.Error):
            self.store.adjust_stock("NOTE-001", 1, "OTHER", reason_text="棚卸")
        self.assertEqual(self.snapshot(), before)

    def test_reason_conflict_preserves_external_stock_without_new_history(self):
        other = InventoryStore(self.path)
        self.addCleanup(other.close)
        other.receive("NOTE-001", 0, 1)
        before = self.snapshot()
        with self.assertRaisesRegex(ValidationError, "在庫が変更"):
            self.store.adjust_stock("NOTE-001", 1, "OTHER", reason_text="棚卸", expected_stock=0)
        self.assertEqual(self.snapshot(), before)

    def test_schema_and_append_only_constraints_remain(self):
        ddl = self.store._connection.execute("SELECT * FROM sqlite_master ORDER BY name").fetchall()
        self.store.adjust_stock("NOTE-001", 1, "OTHER", reason_text="棚卸")
        self.assertEqual(self.store._connection.execute("SELECT * FROM sqlite_master ORDER BY name").fetchall(), ddl)
        self.assertEqual(self.store._connection.execute("PRAGMA user_version").fetchone()[0], 1)
        for sql in ("UPDATE stock_movements SET reason='changed'", "DELETE FROM stock_movements"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store._connection.execute(sql)
        self.assertEqual(self.store._connection.execute("PRAGMA foreign_key_check").fetchall(), [])


class UsabilityGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-usability-gui-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "new.sqlite3"
        self.store = InventoryStore(self.path)
        self.addCleanup(self.store.close)
        seed_legacy_product(self.store, "NOTE-001", "既存ノート", 6, 1)
        self.store.receive("NOTE-001", 0, 20)
        for module in ("app", "stock_gui", "history_gui"):
            for name in ("showinfo", "showerror", "askyesno"):
                patcher = patch(f"{module}.messagebox.{name}", return_value=True)
                patcher.start()
                self.addCleanup(patcher.stop)
        self.app = app.InventoryApp(self.store, db_kind="test")
        self.addCleanup(self.app.destroy)
        self.app.refresh_products(preferred_code="NOTE-001")
        self.pump()

    def pump(self):
        self.app.update_idletasks()
        self.app.update()

    def adjustment(self):
        window = self.app.open_adjustment()
        window.quantity_var.set("1")
        window.reason_var.set("その他")
        self.pump()
        return window

    def test_gui_new_code_rule_and_legacy_edit(self):
        self.app.name_var.set("既存更新")
        self.app.save_product()
        self.assertEqual(self.store.get_product("NOTE-001").name, "既存更新")
        self.app.new_product()
        self.app.name_var.set("新規")
        self.app.case_size_var.set("1")
        self.app.reorder_point_var.set("0")
        for code in ("NEW-1", "NEW_1", " NEW1", "NEW1 ", "ＮＥＷ１", "日本"):
            self.app.code_var.set(code)
            self.app.save_product()
            self.assertEqual(len(self.store.list_products()), 1)
        for code in ("001a", "001A"):
            self.app.new_product()
            self.app.name_var.set("新規")
            self.app.code_var.set(code)
            self.app.case_size_var.set("1")
            self.app.reorder_point_var.set("0")
            self.app.save_product()
            self.assertEqual(self.store.get_product(code).code, code)

    def test_numeric_fullwidth_paste_cannot_write(self):
        before = self.store.get_product("NOTE-001")
        for variable, action in ((self.app.case_size_var, self.app.save_product),
                                 (self.app.reorder_point_var, self.app.save_product),
                                 (self.app.receive_cases_var, self.app.receive_stock),
                                 (self.app.receive_units_var, self.app.receive_stock),
                                 (self.app.ship_quantity_var, self.app.ship_stock)):
            old = variable.get()
            variable.set("１")
            action()
            self.assertEqual(self.store.get_product("NOTE-001"), before)
            variable.set(old)

    def test_blue_values_and_normal_labels_update_after_stock_operations(self):
        self.assertEqual(str(self.app.selected_label.cget("foreground")), "#1756a9")
        labels = self.app.stock_line.winfo_children()
        self.assertEqual([str(label.cget("foreground")) for label in labels],
                         ["", "#1756a9", "", "#1756a9", ""])
        self.app.receive_units_var.set("2")
        self.app.receive_stock()
        self.assertEqual(self.app.stock_number_var.get(), "22")
        self.app.ship_quantity_var.set("1")
        self.app.ship_stock()
        self.assertEqual(self.app.stock_number_var.get(), "21")
        window = self.adjustment()
        window.reason_text_var.set("確認")
        window.save_adjustment()
        self.assertEqual(self.app.stock_number_var.get(), "22")
        shipment = next(item for item in self.store.list_stock_history().items if item.kind == "shipment")
        self.app.refresh_after_stock_change(self.store.cancel_shipment(shipment.id))
        self.assertEqual(self.app.stock_number_var.get(), "23")
        self.assertEqual(self.app.case_number_var.get(), "6")
        self.app.new_product()
        self.assertEqual(str(self.app.selected_label.cget("foreground")), "")
        self.assertFalse(self.app.stock_line.winfo_ismapped())

    def test_cancelled_tags_only_originals_and_survive_search_and_selection(self):
        receipt = self.store.list_stock_history().items[0]
        self.store.cancel_receipt(receipt.id)
        window = self.app.open_history("stock")
        product = self.app.open_history("product")
        self.assertEqual(window.kind_values["初期在庫"], "opening")
        for _ in range(2):
            window.search()
            for item in window.pager.items:
                tags = window.tree.item(str(item.id), "tags")
                self.assertEqual("cancelled_original" in tags, item.id == receipt.id)
            window.tree.selection_set(str(receipt.id))
            self.pump()
            self.assertEqual(window.tree.set(str(receipt.id), "cancelled"), "取消済み")
            self.assertTrue(window.cancelled_font.actual("overstrike"))
        self.assertEqual(str(window.tree.tag_configure("cancelled_original", "foreground")), "#9b2525")
        self.assertFalse(font.nametofont("TkDefaultFont").actual("overstrike"))
        for key in product.tree.get_children():
            self.assertEqual(product.tree.item(key, "tags"), "")
        self.assertEqual(len(window.tree["columns"]), 7)

    def test_cancelled_tags_are_rebuilt_after_paging_and_refresh(self):
        original = self.store.list_stock_history().items[0]
        self.store.cancel_receipt(original.id)
        for _ in range(55):
            self.store.receive("NOTE-001", 0, 1)
        window = self.app.open_history("stock")
        window.next_page()
        self.assertIn("cancelled_original", window.tree.item(str(original.id), "tags"))
        window.previous_page()
        self.assertTrue(all("cancelled_original" not in window.tree.item(key, "tags")
                            for key in window.tree.get_children()))
        window.reload_after_stock_change()
        window.next_page()
        self.assertIn("cancelled_original", window.tree.item(str(original.id), "tags"))

    def test_app_ime_targets_exactly_the_six_editable_input_fields(self):
        actual = tuple(str(entry.cget("textvariable")) for entry in self.app.ime_input.entries)
        expected = tuple(str(variable) for variable in (self.app.code_var, self.app.case_size_var,
                         self.app.reorder_point_var, self.app.receive_cases_var,
                         self.app.receive_units_var, self.app.ship_quantity_var))
        self.assertEqual(actual, expected)
        self.assertNotIn(str(self.app.name_var), actual)

    def test_both_histories_scroll_to_top_only_after_successful_navigation(self):
        for index in range(110):
            self.store.receive("NOTE-001", 0, 1)
            self.store.update_product("NOTE-001", "商品", 6, index)
        for source in ("stock", "product"):
            with self.subTest(source=source):
                window = self.app.open_history(source)
                self.pump()
                window.tree.yview_moveto(0.6)
                self.pump()
                self.assertGreater(window.tree.yview()[0], 0)
                self.assertTrue(window.next_page())
                self.pump()
                self.assertEqual(window.tree.yview()[0], 0)
                window.tree.yview_moveto(0.5)
                self.pump()
                before = (window.pager.page_number, window.tree.get_children(), window.tree.yview())
                with patch.object(window.pager, "_loader", side_effect=sqlite3.OperationalError("injected")):
                    self.assertFalse(window.previous_page())
                self.pump()
                self.assertEqual((window.pager.page_number, window.tree.get_children(), window.tree.yview()), before)
                self.assertTrue(window.previous_page())
                self.pump()
                self.assertEqual(window.tree.yview()[0], 0)
                window.code_var.set("NORESULT")
                window.search()
                self.pump()
                self.assertFalse(window.next_page())
                self.assertFalse(window.previous_page())

    def test_other_input_required_validated_persisted_and_shown_in_detail(self):
        window = self.adjustment()
        self.assertEqual(str(window.reason_text_entry["state"]), "normal")
        count = len(self.store.list_stock_history().items)
        for text in ("", "  ", "x\ny", "x" * 201):
            window.reason_text_var.set(text)
            window.save_adjustment()
            self.assertEqual(len(self.store.list_stock_history().items), count)
        body = "破損：棚卸:確認" + "紙" * 190
        window.reason_text_var.set("  " + body + "  ")
        with patch("stock_gui.messagebox.askyesno", return_value=True) as confirm:
            window.save_adjustment()
        self.assertIn("その他：" + body, confirm.call_args.args[1])
        movement = self.store.list_stock_history().items[0]
        self.assertEqual(movement.reason, "OTHER:" + body)
        history = self.app.open_history("stock")
        history.tree.selection_set(str(movement.id))
        history.open_detail()
        self.assertEqual(dict(history.detail_window.fields)["在庫調整理由"], "その他：" + body)
        self.assertEqual(window.reason_text_var.get(), "")

    def test_reason_switch_clears_old_text_and_fixed_reason_stays_plain(self):
        window = self.adjustment()
        window.reason_text_var.set("古い入力")
        window.reason_var.set("破損")
        self.assertEqual(window.reason_text_var.get(), "")
        self.assertEqual(str(window.reason_text_entry["state"]), "disabled")
        window.save_adjustment()
        self.assertEqual(self.store.list_stock_history().items[0].reason, "DAMAGE")

    def test_other_entry_is_disabled_during_confirmation_and_enter_does_not_submit(self):
        window = self.adjustment()
        window.reason_text_var.set("確認")
        with patch.object(self.store, "adjust_stock", wraps=self.store.adjust_stock) as save:
            window.reason_text_entry.focus_force()
            self.pump()
            for sequence in ("<Return>", "<KeyRelease-Return>"):
                window.reason_text_entry.event_generate(sequence)
                self.pump()
            save.assert_not_called()
            def confirm(*_args, **_kwargs):
                self.assertEqual(str(window.reason_text_entry["state"]), "disabled")
                window.save_adjustment()
                return True
            with patch("stock_gui.messagebox.askyesno", side_effect=confirm):
                window.save_adjustment()
            save.assert_called_once()

    def test_connection_label_actual_path_full_dialog_and_unspecified_role(self):
        self.assertEqual(self.app.db_path, str(self.path.resolve()))
        self.assertIn("接続先：テスト | ", self.app.db_display_var.get())
        with patch("app.messagebox.showinfo") as show:
            self.app.show_connection()
        self.assertIn(str(self.path.resolve()), show.call_args.args[1])
        self.assertIn("起動時の指定値", show.call_args.args[1])
        other = app.InventoryApp(self.store)
        try:
            other.update_idletasks()
            self.assertEqual(other.db_kind, "未指定")
            self.assertIn("未指定", other.db_display_var.get())
        finally:
            other.destroy()

    def test_minimum_layout_keeps_two_toolbar_rows_and_db_label_height(self):
        self.app.geometry("940x690")
        self.app.db_path = "C:\\" + "非常に長いフォルダ\\" * 35 + "test.sqlite3"
        self.pump()
        self.app._fit_db_label()
        self.pump()
        self.assertIn("…", self.app.db_display_var.get())
        self.assertNotIn("\n", self.app.db_display_var.get())
        measure = font.nametofont("TkDefaultFont").measure
        self.assertLessEqual(measure(self.app.db_display_var.get()), self.app.db_label.winfo_width())
        buttons = [child for child in self.app.csv_import_button.master.winfo_children()
                   if child.winfo_class() == "TButton"]
        self.assertEqual(len(buttons), 6)
        self.assertEqual(len({button.winfo_y() for button in buttons}), 2)
        for row in (0, 1):
            self.assertEqual(len([button for button in buttons if button.grid_info()["row"] == row]), 3)
        before = [(widget.winfo_rooty(), widget.winfo_height()) for widget in
                  (self.app.tree, self.app.code_entry, self.app.receive_button, self.app.ship_button)]
        self.app.db_label.grid_remove()
        self.pump()
        self.assertEqual(before, [(widget.winfo_rooty(), widget.winfo_height()) for widget in
                         (self.app.tree, self.app.code_entry, self.app.receive_button, self.app.ship_button)])

    def test_large_values_and_long_name_do_not_overlap_inputs(self):
        self.store.update_product("NOTE-001", "長い商品名" * 8, MAX_INTEGER, 0)
        self.store.adjust_stock("NOTE-001", MAX_INTEGER - 20, "OTHER")
        self.app.refresh_products(preferred_code="NOTE-001")
        self.app.geometry("940x690")
        self.pump()
        labels = self.app.stock_line.winfo_children()
        for left, right in zip(labels, labels[1:]):
            self.assertLessEqual(left.winfo_rootx() + left.winfo_width(), right.winfo_rootx())
        self.assertLessEqual(self.app.stock_line.winfo_rootx() + self.app.stock_line.winfo_width(),
                             self.app.stock_line.master.winfo_rootx() + self.app.stock_line.master.winfo_width())


class UsabilityStartupTests(unittest.TestCase):
    def test_demo_rejects_cli_before_io(self):
        for arguments in (["--db-path", "never-open.sqlite3"], ["--db-kind", "unknown"],
                          ["--db-kind", "test"], ["--db-kind", "production"]):
            with self.subTest(args=arguments), patch("app.prepare_database") as prepare, redirect_stderr(io.StringIO()):
                self.assertEqual(app.main(arguments), 2)
                prepare.assert_not_called()

    def test_help_never_connects(self):
        with patch("app.prepare_database") as prepare, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(app.main(["--help"]), 0)
            self.assertIn("デモ専用", output.getvalue())
            prepare.assert_not_called()

    def test_filename_cannot_select_a_database(self):
        with patch("app.prepare_database") as prepare, redirect_stderr(io.StringIO()):
            for filename in ("test.sqlite3", "production.sqlite3"):
                self.assertEqual(app.main([filename]), 2)
            prepare.assert_not_called()
