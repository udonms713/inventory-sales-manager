"""一時DBと実際のTk部品で候補検索を検証する。実IMEの受入確認は別途必要。"""

from pathlib import Path
import sqlite3
import tempfile
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

from app import InventoryApp
from inventory import InventoryStore, ValidationError
from product_name_suggestions import candidate_bounds
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class CandidateStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-name-candidates-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        path = self.directory / "v4.sqlite3"
        schema.create_v4_database(path)
        self.store = InventoryStore(path)
        self.addCleanup(self.store.close)

    def seed(self):
        for code, name in (("a", "鉛筆12色"), ("A", "鉛筆"), ("B", "鉛筆休売"),
                           ("PENC", "別の商品"), ("P", "100%再生紙"),
                           ("U", "鉛_筆"), ("Q", "' OR 1=1 --"), ("S", "鉛\\筆")):
            self.store.add_product(code, name, 6, 0)
        self.store.deactivate_product("B")

    def test_name_substring_includes_active_and_inactive_in_stable_order(self):
        self.seed()
        for _ in range(3):
            rows = self.store.suggest_product_names("鉛筆")
            self.assertEqual([(row.code, row.is_active) for row in rows],
                             [("A", True), ("a", True), ("B", False)])

    def test_code_only_match_is_excluded_and_existing_search_contract_is_preserved(self):
        self.seed()
        self.assertEqual(self.store.suggest_product_names("PENC"), [])
        self.assertEqual([row.code for row in self.store.list_products("PENC")], ["PENC"])
        self.assertEqual([row.code for row in self.store.list_products("鉛筆")], ["A", "a"])
        self.assertEqual(len(self.store.list_products("鉛筆", include_inactive=True)), 3)

    def test_literals_and_sql_fragment_are_not_patterns_or_sql(self):
        self.seed()
        for query, expected in (("%", ["P"]), ("_", ["U"]), ("\\", ["S"]),
                                ("' OR 1=1 --", ["Q"]), ("不存在", [])):
            with self.subTest(query=query):
                self.assertEqual([row.code for row in self.store.suggest_product_names(query)], expected)

    def test_blank_is_empty_and_outer_spaces_are_ignored(self):
        self.seed()
        for text in ("", " ", "\t\n", "　"):
            self.assertEqual(self.store.suggest_product_names(text), [])
        self.assertEqual(self.store.suggest_product_names(" 鉛筆　"),
                         self.store.suggest_product_names("鉛筆"))

    def test_search_is_read_only_including_schema_and_history(self):
        self.seed()
        connection = self.store._connection
        before = tuple(connection.iterdump())
        changes = connection.total_changes
        statements = []
        connection.set_trace_callback(statements.append)
        connection.execute("PRAGMA query_only=ON")
        try:
            for query in ("鉛筆", "%", "", "該当なし"):
                self.store.suggest_product_names(query)
        finally:
            connection.execute("PRAGMA query_only=OFF")
            connection.set_trace_callback(None)
        self.assertEqual(tuple(connection.iterdump()), before)
        self.assertEqual(connection.total_changes, changes)
        self.assertTrue(all(sql.startswith(("SELECT", "PRAGMA")) for sql in statements))

    def test_same_name_registration_is_allowed_but_duplicate_code_is_rejected(self):
        self.seed()
        self.store.add_product("NEW1", "鉛筆", 6, 0)
        self.store.add_product("NEW2", "鉛筆休売", 6, 0)
        with self.assertRaises(ValidationError):
            self.store.add_product("A", "別名", 6, 0)
        self.assertEqual(self.store.get_product("NEW1").name, "鉛筆")
        self.assertEqual(self.store.get_product("NEW2").name, "鉛筆休売")

    def test_all_matches_are_returned_without_truncation(self):
        for index in range(65):
            self.store.add_product(f"N{index:03}", f"鉛筆{index}", 6, 0)
        self.assertEqual(len(self.store.suggest_product_names("鉛筆")), 65)

    def test_external_add_edit_deactivate_reactivate_and_delete_are_fresh(self):
        self.store.add_product("A", "鉛筆", 6, 0)
        other = InventoryStore(self.store.db_path)
        self.addCleanup(other.close)
        self.assertTrue(self.store.suggest_product_names("鉛筆")[0].is_active)
        other.deactivate_product("A")
        self.assertFalse(self.store.suggest_product_names("鉛筆")[0].is_active)
        other.reactivate_product("A")
        self.assertTrue(self.store.suggest_product_names("鉛筆")[0].is_active)
        other.update_product("A", "筆箱", 6, 0)
        self.assertEqual(self.store.suggest_product_names("鉛筆"), [])
        other.add_product("B", "鉛筆", 6, 0)
        self.assertEqual([row.code for row in self.store.suggest_product_names("鉛筆")], ["B"])
        other.deactivate_product("B")
        other.delete_product("B")
        self.assertEqual(self.store.suggest_product_names("鉛筆"), [])

    def test_v1_v2_v3_v4_are_read_without_migration(self):
        for version in (1, 2, 3, 4):
            with self.subTest(version=version):
                path = self.directory / f"compat-{version}.sqlite3"
                if version != 1:
                    getattr(schema, f"create_v{version}_database")(path)
                store = InventoryStore(path)
                try:
                    store.add_product("A", "鉛筆", 6, 0)
                    before = tuple(store._connection.iterdump())
                    self.assertEqual(store.suggest_product_names("鉛筆")[0].name, "鉛筆")
                    self.assertEqual(tuple(store._connection.iterdump()), before)
                    self.assertEqual(store._schema_version, version)
                finally:
                    store.close()


class CandidateGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-name-candidate-gui-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "v4.sqlite3"
        schema.create_v4_database(path)
        self.store = InventoryStore(path)
        self.addCleanup(self.store.close)
        for code, name in (("A", "鉛筆"), ("B", "鉛筆12色"), ("C", "鉛筆休売"),
                           ("PENC", "別の商品")):
            self.store.add_product(code, name, 6, 0)
        self.store.deactivate_product("C")
        for method in ("showinfo", "showerror", "askyesno"):
            mocked = patch("app.messagebox." + method, return_value=True)
            setattr(self, method, mocked.start())
            self.addCleanup(mocked.stop)
        self.app = InventoryApp(self.store, db_kind="test")
        self.addCleanup(self.app.destroy)
        self.callbacks = []
        self.app.report_callback_exception = lambda *args: self.callbacks.append(args)
        self.app.update()
        self.candidates = self.app.product_name_suggestions

    def tearDown(self):
        self.assertEqual(self.callbacks, [])

    def pump(self, milliseconds=230):
        done = tk.BooleanVar(self.app, value=False)
        self.app.after(milliseconds, done.set, True)
        self.app.wait_variable(done)
        self.app.update()

    def search(self, text="鉛筆"):
        self.app.name_var.set(text)
        self.pump()

    def visible(self):
        return self.candidates.frame is not None and self.candidates.frame.winfo_ismapped()

    def rows(self):
        return [self.candidates.tree.item(item, "values")
                for item in self.candidates.tree.get_children()]

    def test_titles_heading_style_and_other_window_titles(self):
        self.assertEqual(self.app.title(), "在庫・入出荷・売上管理システム")
        labels = []

        def visit(widget):
            for child in widget.winfo_children():
                if isinstance(child, ttk.Label):
                    labels.append(child)
                visit(child)

        visit(self.app)
        heading = next(widget for widget in labels if widget.cget("text") == "在庫・入出荷・売上管理システム")
        self.assertEqual(self.app.tk.splitlist(heading.cget("font")), ("Yu Gothic UI", "18", "bold"))
        for source, title in (("product", "商品マスタ変更履歴"), ("stock", "在庫変動履歴")):
            window = self.app.open_history(source)
            self.assertEqual(window.title(), title)
            window.destroy()
        window = self.app.open_procurement()
        self.assertEqual(window.title(), "仕入・入荷")
        window.destroy()
        self.app.refresh_products(preferred_code="A")
        window = self.app.open_adjustment()
        self.assertEqual(window.title(), "在庫調整")
        window.destroy()

    def test_new_registration_shows_code_name_state_and_count_including_inactive(self):
        self.assertFalse(self.app.include_inactive_var.get())
        self.search()
        self.assertTrue(self.visible())
        self.assertEqual(self.rows(), [("A", "鉛筆", "有効"), ("B", "鉛筆12色", "有効"),
                                      ("C", "鉛筆休売", "無効")])
        self.assertIn("3件", self.candidates.caption.cget("text"))
        self.assertEqual(self.candidates.tree.cget("columns"), ("code", "name", "active"))

    def test_search_filters_are_independent_and_code_only_is_excluded(self):
        self.app.search_var.set("PENC")
        self.app.update()
        before = self.app.tree.get_children()
        self.search()
        self.assertEqual(self.app.tree.get_children(), before)
        self.assertEqual(self.app.search_var.get(), "PENC")
        self.assertFalse(self.app.include_inactive_var.get())
        self.assertEqual(len(self.rows()), 3)
        self.search("PENC")
        self.assertEqual(self.rows(), [])
        self.assertIn("0件", self.candidates.caption.cget("text"))

    def test_blank_and_spaces_hide_without_timers(self):
        for text in ("", " ", "　", "\t"):
            self.search()
            self.app.name_var.set(text)
            self.assertFalse(self.visible())
            self.assertIsNone(self.candidates._timer)

    def test_new_input_immediately_hides_old_results_then_shows_current_results(self):
        self.search()
        self.app.name_var.set("鉛筆12")
        self.assertFalse(self.visible())
        self.pump()
        self.assertEqual(self.rows(), [("B", "鉛筆12色", "有効")])

    def test_editing_and_successful_registration_hide_and_cancel_candidates(self):
        self.search()
        self.app.refresh_products(preferred_code="A")
        self.pump()
        self.assertFalse(self.visible())
        self.assertIsNone(self.candidates._timer)
        self.app.name_var.set("鉛筆編集")
        self.pump()
        self.assertFalse(self.visible())
        self.app.new_product()
        self.app.update()
        self.search()
        self.app.code_var.set("NEW")
        self.app.case_size_var.set("6")
        self.app.reorder_point_var.set("0")
        self.app.save_button.invoke()
        self.pump()
        self.assertEqual(self.store.get_product("NEW").name, "鉛筆")
        self.assertFalse(self.visible())
        self.assertIsNone(self.candidates._timer)

    def test_inactive_same_name_allows_registration_and_existing_code_still_fails(self):
        self.search("鉛筆休売")
        self.app.code_var.set("A")
        self.app.case_size_var.set("6")
        self.app.reorder_point_var.set("0")
        self.assertFalse(self.app.save_button.instate(["disabled"]))
        self.app.save_button.invoke()
        self.showerror.assert_called_once()
        self.assertEqual(self.app.name_var.get(), "鉛筆休売")
        self.app.code_var.set("NEW")
        self.app.save_button.invoke()
        self.assertEqual(self.store.get_product("NEW").name, "鉛筆休売")

    def test_close_reopen_and_scroll_do_not_change_entered_values(self):
        self.app.code_var.set("NEW")
        self.search()
        self.candidates.tree.event_generate("<Button-1>", x=15, y=35)
        self.candidates.tree.event_generate("<MouseWheel>", delta=-120)
        self.candidates.close_button.event_generate("<Button-1>")
        self.app.update()
        self.assertFalse(self.visible())
        self.assertIsNone(self.candidates._timer)
        self.assertEqual((self.app.code_var.get(), self.app.name_var.get()), ("NEW", "鉛筆"))
        self.app.name_entry.event_generate("<FocusIn>")
        self.pump()
        self.assertTrue(self.visible())
        self.assertEqual(self.candidates.tree.selection(), ())

    def test_many_matches_scroll_to_last_and_long_names_have_horizontal_scroll(self):
        for index in range(40):
            self.store.add_product(f"N{index:03}", "鉛筆" + "長い商品名" * 20 + str(index), 6, 0)
        self.search()
        self.assertEqual(len(self.rows()), 43)
        self.assertIn("43件", self.candidates.caption.cget("text"))
        self.assertTrue(self.candidates.vertical.winfo_ismapped())
        self.app.tk.call(self.candidates.vertical.cget("command"), "moveto", 1)
        self.app.tk.call(self.candidates.horizontal.cget("command"), "moveto", 1)
        self.app.update()
        self.assertEqual(self.candidates.tree.yview()[1], 1.0)
        self.assertGreater(self.candidates.tree.xview()[0], 0)
        self.assertTrue(self.candidates.tree.bbox(self.candidates.tree.get_children()[-1]))
        self.assertEqual(self.app.name_var.get(), "鉛筆")

    def test_debounce_runs_only_latest_query_and_reuses_one_frame(self):
        with patch.object(self.store, "suggest_product_names", wraps=self.store.suggest_product_names) as search:
            for text in ("え", "えん", "鉛", "鉛筆", "", "鉛筆12"):
                self.app.name_var.set(text)
            self.pump()
            search.assert_called_once_with("鉛筆12")
        frame = self.candidates.frame
        self.search("鉛筆")
        self.assertIs(self.candidates.frame, frame)
        self.assertFalse(any(isinstance(widget, tk.Toplevel) for widget in self.app.winfo_children()))

    def test_database_failure_is_distinct_from_no_match_and_recovers(self):
        with patch.object(self.store, "suggest_product_names", side_effect=sqlite3.OperationalError("locked")):
            self.search()
            self.assertIn("取得できません", self.candidates.caption.cget("text"))
            self.assertNotIn("0件", self.candidates.caption.cget("text"))
            self.assertEqual(self.rows(), [])
            self.assertFalse(self.app.save_button.instate(["disabled"]))
            self.showerror.assert_not_called()
        self.pump(1250)
        self.assertEqual(len(self.rows()), 3)

    def test_visible_candidates_refresh_external_lifecycle_changes_without_losing_scroll(self):
        self.search()
        other = InventoryStore(self.store.db_path)
        self.addCleanup(other.close)
        other.deactivate_product("A")
        self.pump(1250)
        self.assertEqual(self.rows()[0], ("A", "鉛筆", "無効"))
        other.reactivate_product("A")
        self.pump(1250)
        self.assertEqual(self.rows()[0], ("A", "鉛筆", "有効"))

    def test_candidate_display_does_not_write_to_database(self):
        before = tuple(self.store._connection.iterdump())
        changes = self.store._connection.total_changes
        self.search()
        self.search("なし")
        self.candidates.hide()
        self.assertEqual(tuple(self.store._connection.iterdump()), before)
        self.assertEqual(self.store._connection.total_changes, changes)

    def test_focus_and_input_survive_display_mouse_scroll_and_close(self):
        self.app.name_entry.focus_force()
        self.app.update()
        self.search()
        self.assertIs(self.app.focus_get(), self.app.name_entry)
        self.assertIsNone(self.app.grab_current())
        self.candidates.tree.event_generate("<Button-1>", x=15, y=35)
        self.candidates.vertical.event_generate("<Button-1>", x=4, y=20)
        self.candidates.vertical.event_generate("<ButtonRelease-1>", x=4, y=20)
        self.candidates.tree.event_generate("<MouseWheel>", delta=-120)
        self.app.update()
        self.assertIs(self.app.focus_get(), self.app.name_entry)
        self.candidates.close_button.event_generate("<Button-1>")
        self.app.update()
        self.assertIs(self.app.focus_get(), self.app.name_entry)
        self.assertEqual(self.app.name_var.get(), "鉛筆")

    def test_japanese_edit_notifications_do_not_rewrite_text_selection_or_cursor(self):
        self.app.name_entry.focus_force()
        for text in ("え", "えん", "えんぴつ", "鉛筆"):
            self.app.name_var.set(text)
            self.app.name_entry.icursor(1)
            self.app.name_entry.selection_range(0, 1)
            self.pump()
            self.assertEqual(self.app.name_var.get(), text)
            self.assertEqual(self.app.name_entry.index("insert"), 1)
            self.assertTrue(self.app.name_entry.selection_present())
        # 実際のIME変換操作を再現したという判定には使用しない。
        self.assertNotIn(self.app.name_entry, self.app.half_width_entries)

    def test_minimum_and_initial_layout_preserve_controls_and_listing_bounds(self):
        for size in ("960x600", "940x560"):
            self.candidates.hide()
            self.app.geometry(size)
            self.app.update()
            widgets = (self.app.tree, self.app.name_entry, self.app.code_entry,
                       self.app.save_button, self.app.master_price_entry,
                       self.app.price_csv_button, self.app.product_state_button,
                       self.app.delete_product_button, self.app.csv_import_button,
                       self.app.csv_template_button, self.app.backup_button)
            before = [(widget.winfo_rootx(), widget.winfo_rooty(),
                       widget.winfo_width(), widget.winfo_height()) for widget in widgets]
            self.search()
            after = [(widget.winfo_rootx(), widget.winfo_rooty(),
                      widget.winfo_width(), widget.winfo_height()) for widget in widgets]
            self.assertEqual(after, before)
            frame = self.candidates.frame
            self.assertGreaterEqual(frame.winfo_x(), 0)
            self.assertGreaterEqual(frame.winfo_y(), 0)
            self.assertLessEqual(frame.winfo_x() + frame.winfo_width(), self.app.winfo_width())
            self.assertLessEqual(frame.winfo_y() + frame.winfo_height(), self.app.winfo_height())
            entry = self.app.name_entry
            self.assertTrue(frame.winfo_rooty() + frame.winfo_height() <= entry.winfo_rooty()
                            or frame.winfo_rooty() >= entry.winfo_rooty() + entry.winfo_height())
            self.assertEqual(self.app.minsize(), (940, 560))

    def test_hide_unmap_and_close_remove_owned_timers_events_and_frame(self):
        self.search()
        timer = self.candidates._timer
        self.app.withdraw()
        self.app.update()
        self.assertIsNone(self.candidates._timer)
        self.assertNotIn(timer, self.app.tk.call("after", "info"))
        self.app.deiconify()
        self.app.update()
        self.search()
        frame = self.candidates.frame
        timer = self.candidates._timer
        bindings = tuple(self.candidates._bindings)
        self.candidates.close()
        self.assertFalse(frame.winfo_exists())
        self.assertNotIn(timer, self.app.tk.call("after", "info"))
        self.assertEqual(self.app.name_var.trace_info(), [])
        for widget, sequence, identifier in bindings:
            self.assertNotIn(identifier, widget.bind(sequence))
        self.app.name_var.set("鉛筆")
        self.pump()
        self.assertIsNone(self.candidates._timer)


class CandidatePlacementTests(unittest.TestCase):
    def test_bounds_choose_below_above_and_reduce_height_without_covering_entry(self):
        for entry_y in (10, 250, 500):
            for window_width, window_height in ((960, 600), (940, 560)):
                with self.subTest(entry_y=entry_y, size=(window_width, window_height)):
                    x, y, width, height = candidate_bounds(800, entry_y, 200, 24,
                                                          window_width, window_height, 350)
                    self.assertGreaterEqual(x, 0)
                    self.assertGreaterEqual(y, 0)
                    self.assertLessEqual(x + width, window_width)
                    self.assertLessEqual(y + height, window_height)
                    self.assertTrue(y + height <= entry_y or y >= entry_y + 24)


if __name__ == "__main__":
    unittest.main()
