"""実Tkinterで履歴画面・Enterの分離・読み取り専用動作を確認する。"""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from app import InventoryApp
from history_view import product_row, stock_row
from inventory import InventoryStore
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class HistoryGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-history-gui-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "explicit-gui.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        clock_patch = patch("schema.current_timestamps",
                            return_value=("2026-10-29", "2026-10-29T15:35:00Z"))
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.store.add_product("P", "過去の商品名", 6, 2)
        self.store.receive("P", 1, 2)
        self.receipt_id = self.store.list_stock_history().items[0].id
        self.store.ship("P", 1)
        self.store.update_product("P", "現在の商品名", 12, 3)
        self.showerror_patch = patch("history_gui.messagebox.showerror")
        self.showerror = self.showerror_patch.start()
        self.addCleanup(self.showerror_patch.stop)
        success_patch = patch("app.messagebox.showinfo")
        self.showinfo = success_patch.start()
        self.addCleanup(success_patch.stop)
        try:
            self.app = InventoryApp(self.store)
        except tk.TclError as exc:
            if "no display name" in str(exc).lower() or "connect to display" in str(exc).lower():
                self.skipTest(f"Tk display unavailable: {exc}")
            raise
        self.addCleanup(self.app.destroy)
        self.app.withdraw()
        self.pump()

    def pump(self):
        self.app.update_idletasks()
        self.app.update()

    def open_window(self, source="stock"):
        window = self.app.open_history(source)
        self.pump()
        return window

    def select(self, window, history_id):
        window.tree.selection_set(str(history_id))
        self.pump()

    def displayed_state(self, window):
        """入力欄とは独立した、表示済み履歴とページ移動の状態を取得する。"""
        ids = window.tree.get_children()
        return (ids, tuple(window.tree.item(key, "values") for key in ids),
                window.tree.selection(), window.pager.items, window.pager.filters,
                window.pager.page_number, tuple(window.pager._cursors), window.pager._next_cursor,
                window.page_var.get(), window.previous_button.state(), window.next_button.state(),
                window.detail_window)

    def test_draft_edits_preserve_rows_page_selection_and_detail_until_search(self):
        for _ in range(100):
            self.store.receive("P", 0, 1)
        window = self.open_window()
        window.kind_var.set("入荷")
        window.search_button.invoke()
        window.next_button.invoke()
        self.assertEqual(len(window.pager.items), 50)
        self.assertEqual(window.pager.page_number, 2)
        self.select(window, window.pager.items[0].id)
        window.open_detail()
        before, database = self.displayed_state(window), self.database.read_bytes()
        with patch.object(window.pager, "_loader", wraps=window.pager._loader) as load, \
                patch.object(window, "_render", wraps=window._render) as render:
            window.code_entry.insert(0, "MISSING")
            self.assertEqual(self.displayed_state(window), before)
            for variable, value in ((window.kind_var, "出荷"), (window.shipment_kind_var, "販売"),
                                    (window.date_start_var, "2026-11-01"),
                                    (window.date_end_var, "2026-10-01")):
                variable.set(value)
                self.pump()
                self.assertEqual(self.displayed_state(window), before)
                self.assertTrue(window.detail_window.winfo_exists())
            window.kind_combo.event_generate("<<ComboboxSelected>>")
            window.shipment_kind_combo.event_generate("<<ComboboxSelected>>")
            self.pump()
            load.assert_not_called()
            render.assert_not_called()
        self.assertEqual(self.database.read_bytes(), database)

    def test_draft_filters_leave_paging_and_refresh_on_applied_conditions(self):
        for _ in range(100):
            self.store.receive("P", 0, 1)
        window = self.open_window()
        window.code_var.set("P")
        window.kind_var.set("入荷")
        window.date_start_var.set("2026-10-29")
        window.date_end_var.set("2026-10-29")
        window.search_button.invoke()
        applied = window.pager.filters
        expected = [row[0] for row in self.store._connection.execute(
            "SELECT id FROM stock_movements WHERE kind = 'receipt' ORDER BY id DESC")]
        window.next_button.invoke()
        window.code_var.set("MISSING")
        window.kind_var.set("出荷")
        window.shipment_kind_var.set("その他")
        window.date_start_var.set("invalid")
        window.next_button.invoke()
        self.assertEqual(window.pager.page_number, 3)
        self.assertEqual([item.id for item in window.pager.items], expected[100:])
        self.assertEqual(window.pager.filters, applied)
        window.previous_button.invoke()
        self.assertEqual([item.id for item in window.pager.items], expected[50:100])
        window.refresh_button.invoke()
        self.assertEqual(window.pager.page_number, 1)
        self.assertEqual([item.id for item in window.pager.items], expected[:50])
        self.assertEqual(window.pager.filters, applied)
        self.assertEqual(window.code_var.get(), "MISSING")
        self.assertEqual(window.kind_var.get(), "出荷")
        self.assertEqual(window.shipment_kind_var.get(), "その他")
        self.assertEqual(window.date_start_var.get(), "invalid")
        self.showerror.assert_not_called()

    def test_failed_search_keeps_applied_page_rows_selection_and_details(self):
        for _ in range(60):
            self.store.receive("P", 0, 1)
        window = self.open_window()
        window.kind_var.set("入荷")
        window.search_button.invoke()
        window.next_button.invoke()
        self.select(window, window.pager.items[0].id)
        window.open_detail()
        before = self.displayed_state(window)
        window.date_start_var.set("2026-02-30")
        self.assertFalse(window.search())
        self.assertEqual(self.displayed_state(window), before)
        self.assertIn("業務日付", window.status_var.get())
        window.date_start_var.set("")
        window.code_var.set("MISSING")
        with patch.object(window.pager, "_loader", side_effect=sqlite3.OperationalError("read failed")):
            self.assertFalse(window.search())
        self.assertEqual(self.displayed_state(window), before)
        self.assertTrue(window.detail_window.winfo_exists())
        self.assertIn("履歴を取得できません", window.status_var.get())
        self.assertNotIn("履歴がありません", window.status_var.get())
        self.assertEqual(self.showerror.call_count, 2)

    def test_product_history_draft_code_keeps_page_until_explicit_search(self):
        for index in range(55):
            self.store.update_product("P", f"商品{index}", 6, 2)
        window = self.open_window("product")
        window.next_button.invoke()
        self.select(window, window.pager.items[0].id)
        window.open_detail()
        before = self.displayed_state(window)
        window.code_var.set("MISSING")
        self.assertEqual(self.displayed_state(window), before)
        window.refresh_button.invoke()
        self.assertEqual(window.pager.page_number, 1)
        self.assertEqual(len(window.pager.items), 50)
        self.assertIsNone(window.pager.filters["product_code"])
        self.assertEqual(window.code_var.get(), "MISSING")
        window.search_button.invoke()
        self.assertEqual(window.pager.items, ())
        self.assertEqual(window.pager.filters, {"product_code": "MISSING"})
        self.assertEqual(window.pager.page_number, 1)
        self.assertIn("履歴がありません", window.status_var.get())

    def test_v1_v2_gui_refresh_keeps_applied_unknown_shipments_despite_drafts(self):
        for version in (1, 2):
            with self.subTest(version=version):
                database = self.database.with_name(f"v{version}-draft-ui.sqlite3")
                if version == 2:
                    schema.create_v2_database(database)
                with closing(InventoryStore(database)) as store:
                    store.add_product("A", "旧商品", 6, 0)
                    store.receive("A", bottles=100)
                    for _ in range(51):
                        store.ship("A", 1)
                    expected = [row[0] for row in store._connection.execute(
                        "SELECT id FROM stock_movements WHERE kind = 'shipment' ORDER BY id DESC")]
                    store.cancel_shipment(expected[0])
                    before = database.read_bytes()
                    app = InventoryApp(store, db_kind="test")
                    try:
                        app.withdraw()
                        window = app.open_history("stock")
                        app.update()
                        window.kind_var.set("出荷")
                        window.shipment_kind_var.set("区分不明")
                        window.search_button.invoke()
                        applied = window.pager.filters
                        window.next_button.invoke()
                        self.assertEqual([item.id for item in window.pager.items], expected[50:])
                        window.code_var.set("MISSING")
                        window.shipment_kind_var.set("販売")
                        window.date_start_var.set("invalid")
                        window.refresh_button.invoke()
                        self.assertEqual(window.pager.filters, applied)
                        self.assertEqual([item.id for item in window.pager.items], expected[:50])
                        self.assertEqual(window.pager.page_number, 1)
                        self.assertTrue(window.pager.items[0].is_cancelled)
                        self.assertTrue(all(item.shipment_kind is None for item in window.pager.items))
                        self.assertEqual(schema.validate_schema(store._connection), version)
                        self.assertEqual(database.read_bytes(), before)
                    finally:
                        app.destroy()
        self.showerror.assert_not_called()

    def enter_events(self):
        # Windows Tkのevent_generate("<KP_Enter>")は別文字になる。
        # 実際のWindowsテンキーEnterはReturn + extended-keyフラグとして届く。
        keypad = (("<Return>", {"state": 0x20000}),
                  ("<KeyRelease-Return>", {"state": 0x20000})) if (
                      self.app.tk.call("tk", "windowingsystem") == "win32") else (
                          ("<KP_Enter>", {}), ("<KeyRelease-KP_Enter>", {}))
        return (("<Return>", {}), ("<KeyRelease-Return>", {}), *keypad)

    def test_two_types_coexist_and_each_type_is_reused_without_refetch(self):
        stock = self.open_window()
        product = self.open_window("product")
        self.assertIsNot(stock, product)
        with patch.object(stock.reader, "list_stock_history") as fetch:
            stock.withdraw()
            self.assertIs(self.app.open_history("stock"), stock)
            self.pump()
            self.assertEqual(stock.state(), "normal")
            fetch.assert_not_called()
        self.assertEqual(stock.title(), "在庫変動履歴")
        self.assertEqual(product.title(), "商品マスタ変更履歴")

    def test_destroy_closes_reader_and_reopening_uses_new_window(self):
        window = self.open_window()
        with patch.object(window.reader, "close", wraps=window.reader.close) as close:
            window.destroy()
            self.pump()
            close.assert_called_once()
        with self.assertRaises(sqlite3.ProgrammingError):
            window.reader.list_stock_history()
        self.assertIsNot(self.open_window(), window)

    def test_rows_show_past_names_jst_and_signed_delta(self):
        for source, loader, formatter in (
            ("product", self.store.list_product_history, product_row),
            ("stock", self.store.list_stock_history, stock_row),
        ):
            with self.subTest(source=source):
                window = self.open_window(source)
                items = loader().items
                self.assertEqual(len(window.tree.get_children()), len(items))
                for item in items:
                    self.assertEqual(window.tree.item(str(item.id), "values"), formatter(item))
                if source == "stock":
                    self.assertEqual(window.tree.set(str(self.receipt_id), "name"), "過去の商品名")
                    self.assertEqual(window.tree.set(str(self.receipt_id), "recorded_at"),
                                     "2026-10-30 00:35")
                    self.assertEqual(window.tree.set(str(self.receipt_id), "business_date"), "2026-10-29")
                    self.assertEqual(window.tree.set(str(self.receipt_id), "delta"), "+8")

    def test_details_fetch_balances_only_on_request_and_show_missing_values(self):
        with patch("inventory.HistoryReader.get_stock_history", autospec=True,
                   side_effect=lambda reader, key: self.store.get_stock_history(key)) as get_detail:
            window = self.open_window()
            get_detail.assert_not_called()
            self.select(window, self.receipt_id)
            window.detail_button.invoke()
            self.pump()
            get_detail.assert_called_once_with(window.reader, self.receipt_id)
        fields = dict(window.detail_window.fields)
        self.assertEqual(fields["履歴時点の商品名"], "過去の商品名")
        self.assertEqual(fields["操作前の在庫数"], "0")
        self.assertEqual(fields["操作後の在庫数"], "8")
        self.assertEqual(fields["入荷時のケース数"], "1")
        self.assertEqual(fields["入荷時のバラ数量"], "2")
        self.assertEqual(fields["当時のケース入数"], "6")
        self.assertEqual(fields["在庫調整理由"], "なし")
        self.assertEqual(fields["元履歴ID"], "なし")
        self.assertEqual(fields["取消履歴ID"], "なし")

    def test_product_detail_first_revision_has_no_before_values(self):
        window = self.open_window("product")
        first = self.store.list_product_history().items[-1]
        self.select(window, first.id)
        window.open_detail()
        fields = dict(window.detail_window.fields)
        self.assertEqual(fields["操作区分"], "登録")
        self.assertEqual(fields["変更前の商品名"], "なし")
        self.assertEqual(fields["変更前のケース入数"], "なし")
        self.assertEqual(fields["変更前の発注点"], "なし")
        self.assertEqual(fields["変更後の商品名"], "過去の商品名")

    def test_filter_edits_keep_cursors_without_fetch_and_refresh_keeps_applied_conditions(self):
        for _ in range(100):
            self.store.receive("P", 0, 1)
        window = self.open_window()
        window.next_button.invoke()
        self.assertEqual(window.pager.page_number, 2)
        displayed = self.displayed_state(window)
        with patch.object(window.pager, "_loader", wraps=window.pager._loader) as load:
            window.code_var.set("P")
            window.kind_var.set("入荷")
            window.date_start_var.set("2026-10-01")
            window.date_end_var.set("2026-12-31")
            load.assert_not_called()
            self.assertEqual(self.displayed_state(window), displayed)
            self.assertEqual(window.pager.page_number, 2)
            self.assertTrue(window.pager.has_previous)
            self.assertTrue(window.pager.has_next)
            window.search_button.invoke()
            self.assertEqual(len(window.tree.get_children()), 50)
            window.next_button.invoke()
            self.assertEqual(window.pager.page_number, 2)
            expected_filters = window.pager.filters
            window.code_var.set("MISSING")
            window.date_start_var.set("invalid")
            window.refresh_button.invoke()
            self.assertEqual(window.pager.page_number, 1)
            self.assertEqual(window.pager.filters, expected_filters)
            self.assertEqual(len(window.tree.get_children()), 50)
            self.assertTrue(all(item.product_code == "P" and item.kind == "receipt"
                                for item in window.pager.items))
            self.assertEqual(window.code_var.get(), "MISSING")
            self.assertEqual(window.kind_var.get(), "入荷")
            self.assertEqual(window.date_start_var.get(), "invalid")
            self.assertEqual(window.date_end_var.get(), "2026-12-31")
            self.assertEqual(load.call_args.kwargs["cursor"], None)

    def test_next_previous_and_repeat_search_buttons_have_correct_states(self):
        for _ in range(100):
            self.store.receive("P", 0, 1)
        window = self.open_window()
        first_ids = window.tree.get_children()
        self.assertEqual(len(first_ids), 50)
        self.assertTrue(window.previous_button.instate(["disabled"]))
        self.assertFalse(window.next_button.instate(["disabled"]))
        window.next_button.invoke()
        self.assertEqual(len(window.tree.get_children()), 50)
        window.next_button.invoke()
        self.assertEqual(len(window.tree.get_children()), 2)
        self.assertTrue(window.next_button.instate(["disabled"]))
        window.previous_button.invoke()
        self.assertEqual(window.pager.page_number, 2)
        window.search_button.invoke()
        self.assertEqual(window.tree.get_children(), first_ids)
        self.assertTrue(window.previous_button.instate(["disabled"]))

    def test_empty_results_are_normal_and_detail_and_paging_are_disabled(self):
        for source in ("stock", "product"):
            window = self.open_window(source)
            window.code_var.set("DOES-NOT-EXIST")
            window.search()
            self.assertEqual(window.tree.get_children(), ())
            self.assertIn("履歴がありません", window.status_var.get())
            for button in (window.previous_button, window.next_button, window.detail_button):
                self.assertTrue(button.instate(["disabled"]))
            window.open_detail()
        self.showerror.assert_not_called()

    def test_dates_are_inclusive_and_invalid_date_shows_error(self):
        window = self.open_window()
        window.date_start_var.set("2026-10-29")
        window.date_end_var.set("2026-10-29")
        window.search()
        self.assertEqual(len(window.tree.get_children()), 2)
        window.date_start_var.set("2026-02-30")
        self.assertFalse(window.search())
        self.showerror.assert_called_once()
        self.assertTrue(window.winfo_exists())
        self.assertIn("業務日付", window.status_var.get())

    def test_legacy_shipments_filter_unknown_and_ignore_hidden_category(self):
        shipment = self.store.list_stock_history(kind="shipment").items[0]
        self.store.cancel_shipment(shipment.id)
        before = self.database.read_bytes()
        window = self.open_window()
        window.kind_var.set("出荷")
        self.pump()
        self.assertTrue(window.shipment_kind_combo.winfo_viewable())
        self.assertEqual(window.shipment_kind_var.get(), "すべて")
        for label in ("すべて", "区分不明"):
            window.shipment_kind_var.set(label)
            window.search_button.invoke()
            self.assertEqual(window.tree.get_children(), (str(shipment.id),))
            self.assertIsNone(window.pager.items[0].shipment_kind)
            self.assertTrue(window.pager.items[0].is_cancelled)
            self.assertEqual(window.tree.set(str(shipment.id), "cancelled"), "取消済み")
        for label in ("販売", "補充用出荷（非販売）", "その他"):
            window.shipment_kind_var.set(label)
            window.search_button.invoke()
            self.assertEqual(window.tree.get_children(), ())
        window.kind_var.set("入荷")
        self.pump()
        window.search_button.invoke()
        self.assertFalse(window.shipment_kind_combo.winfo_ismapped())
        self.assertEqual(window.tree.get_children(), (str(self.receipt_id),))
        self.assertNotIn("shipment_kind", window.pager.filters)
        self.assertEqual(self.database.read_bytes(), before)
        self.showerror.assert_not_called()

    def test_list_database_error_keeps_window_and_previous_page(self):
        window = self.open_window()
        before = window.tree.get_children()
        with patch.object(window.pager, "_loader", side_effect=sqlite3.OperationalError("read failed")):
            self.assertFalse(window.search())
        self.assertEqual(window.tree.get_children(), before)
        self.assertTrue(window.winfo_exists())
        self.assertIn("履歴を取得できませんでした", window.status_var.get())
        self.showerror.assert_called_once()

    def test_detail_database_error_does_not_open_detail_or_destroy_list(self):
        window = self.open_window()
        self.select(window, self.receipt_id)
        with patch.object(window.reader, "get_stock_history", side_effect=sqlite3.OperationalError("detail failed")):
            window.open_detail()
        self.assertIsNone(window.detail_window)
        self.assertTrue(window.winfo_exists())
        self.showerror.assert_called_once()

    def test_open_database_error_is_displayed_without_crashing_main(self):
        with patch.object(self.store, "open_history_reader", side_effect=sqlite3.OperationalError("open failed")):
            self.assertIsNone(self.app.open_history("stock"))
        self.assertEqual(self.app._history_windows, {})
        self.showerror.assert_called_once()
        self.assertTrue(self.app.winfo_exists())

    def test_real_database_busy_error_is_displayed(self):
        window = self.open_window()
        window.reader._connection.execute("PRAGMA busy_timeout = 20")
        lock = sqlite3.connect(self.database)
        try:
            lock.execute("BEGIN EXCLUSIVE")
            self.assertFalse(window.search())
        finally:
            lock.rollback()
            lock.close()
        self.assertIn(schema.DB_BUSY_MESSAGE, window.status_var.get())
        self.assertTrue(window.search())

    def test_enter_keeps_drafts_and_results_before_widget_class_and_global_bindings(self):
        for index in range(55):
            self.store.receive("P", 0, 1)
            self.store.update_product("P", f"商品{index}", 6, 2)
        self.app.deiconify()
        escaped = []
        sequences = ("<Return>", "<KeyRelease-Return>", "<KP_Enter>", "<KeyRelease-KP_Enter>")
        for sequence in sequences:
            self.app.bind_all(sequence, lambda _event: escaped.append(True))
        try:
            for source in ("stock", "product"):
                with self.subTest(source=source):
                    window = self.open_window(source)
                    window.next_button.invoke()
                    self.select(window, window.pager.items[0].id)
                    window.open_detail()
                    before, database = self.displayed_state(window), self.database.read_bytes()
                    window.code_var.set("MISSING")
                    controls = list(window.filter_widgets)
                    if source == "stock":
                        window.kind_var.set("出荷")
                        window.shipment_kind_var.set("販売")
                        window.date_start_var.set("2026-10-01")
                        window.date_end_var.set("2026-12-31")
                        controls.extend((window.shipment_kind_combo, window.cancel_button))
                    controls.extend((window.search_button, window.refresh_button, window.tree,
                                     window.previous_button, window.next_button, window.detail_button))
                    for sequence in sequences:
                        self.assertTrue(self.app.bind_class(window.bindtags()[0], sequence))
                    with patch.object(window.pager, "search", wraps=window.pager.search) as fetch, \
                            patch.object(window.pager, "_loader", wraps=window.pager._loader) as load:
                        for widget in controls:
                            widget.focus_force()
                            self.pump()
                            self.assertEqual(self.app.focus_get(), widget)
                            focused = self.displayed_state(window)
                            self.assertEqual(focused[:9], before[:9])
                            self.assertEqual(focused[-1], before[-1])
                            for sequence, options in self.enter_events():
                                widget.event_generate(sequence, **options)
                                self.pump()
                                self.assertEqual(self.displayed_state(window), focused)
                                self.assertTrue(window.detail_window.winfo_exists())
                        fetch.assert_not_called()
                        load.assert_not_called()
                    self.assertEqual(self.database.read_bytes(), database)
                    window.destroy()
                    self.pump()
            self.assertEqual(escaped, [])
        finally:
            for sequence in sequences:
                self.app.unbind_all(sequence)

    def test_history_enter_cannot_execute_any_of_four_main_actions(self):
        self.app.deiconify()
        for action, method in (("register", "add_product"), ("update", "update_product"),
                               ("receive", "receive"), ("ship", "ship")):
            with self.subTest(action=action):
                if action == "register":
                    self.app.new_product()
                    self.app.code_var.set("NEW")
                    self.app.name_var.set("登録待ち")
                    button = self.app.save_button
                else:
                    self.app.refresh_products(preferred_code="P")
                    self.app.name_var.set("更新待ち")
                    self.app.receive_cases_var.set("1")
                    self.app.ship_quantity_var.set("1")
                    button = {"update": self.app.save_button, "receive": self.app.receive_button,
                              "ship": self.app.ship_button}[action]
                window = self.open_window("product" if action in ("register", "update") else "stock")
                window.code_entry.focus_force()
                self.pump()
                before = self.database.read_bytes()
                with patch.object(self.store, method, wraps=getattr(self.store, method)) as operation:
                    for sequence, options in self.enter_events():
                        window.code_entry.event_generate(sequence, **options)
                        self.pump()
                    # Return remaining after closing a detail also cannot invoke
                    # the main button when focus returns to that button.
                    item = window.tree.get_children()[0]
                    self.select(window, item)
                    window.open_detail()
                    self.pump()
                    detail = window.detail_window
                    detail.close_button.focus_force()
                    self.pump()
                    detail.close_button.event_generate("<Return>")
                    self.pump()
                    self.assertFalse(detail.winfo_exists())
                    button.focus_force()
                    self.pump()
                    for sequence, options in self.enter_events():
                        button.event_generate(sequence, **options)
                        self.pump()
                    operation.assert_not_called()
                self.assertEqual(self.database.read_bytes(), before)
        self.showinfo.assert_not_called()
        self.showerror.assert_not_called()

    def test_all_history_gui_operations_leave_database_bytes_unchanged(self):
        before = self.database.read_bytes()
        for source in ("product", "stock"):
            window = self.open_window(source)
            self.assertIsNot(window.reader._connection, self.store._connection)
            for method in ("receive", "ship", "add_product", "cancel_receipt", "adjust_stock"):
                self.assertFalse(hasattr(window.reader, method))
            for history_id in window.tree.get_children():
                self.select(window, history_id)
                window.open_detail()
                window.detail_window.close_button.invoke()
            window.code_var.set("P")
            window.search_button.invoke()
            window.refresh_button.invoke()
            window.destroy()
            self.pump()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.store._connection.execute("PRAGMA user_version").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
