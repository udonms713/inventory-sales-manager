"""Real Tkinter and real disposable v3 storage; native IME boundary is simulated."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from app import InventoryApp
from inventory import ConflictError, InventoryStore, SHIPMENT_KINDS
import schema
from tests.test_windows_ime import FakeIme


WORKSPACE = Path(__file__).resolve().parents[1]
DEFAULT = object()


class SalesGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-sales-gui-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "explicit-v3.sqlite3"
        schema.create_v3_database(self.database)
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("A", "ノート", 6, 2, sale_unit_price_yen=150)
        self.store.add_product("B", "赤ペン", 12, 1)
        self.store.receive("A", bottles=1000)
        for name in ("showerror", "showinfo", "askyesno"):
            popup = patch(f"app.messagebox.{name}", return_value=True)
            setattr(self, name, popup.start())
            self.addCleanup(popup.stop)
        self.app = InventoryApp(self.store, db_kind="test")
        self.app.ime_input.backend = FakeIme()
        self.callbacks = []
        self.app.report_callback_exception = lambda *args: self.callbacks.append(args)
        self.addCleanup(self.close_app)
        self.app.withdraw()
        self.app.refresh_products(preferred_code="A")
        self.pump()

    def close_app(self):
        if self.app is not None:
            self.app.destroy()
            self.app = None

    def tearDown(self):
        self.close_app()
        self.assertEqual(self.callbacks, [])

    def pump(self):
        self.app.update_idletasks()
        self.app.update()

    def snapshot(self):
        return {name: [tuple(row) for row in self.store._connection.execute(f'SELECT * FROM "{name}"')]
                for kind, name, _, _ in schema._objects(self.store._connection) if kind == "table"}

    def fill_shipment(self, *, kind="SALE", price=DEFAULT, quantity="2", reason=""):
        self.app.shipment_kind_var.set(SHIPMENT_KINDS[kind])
        self.app.ship_quantity_var.set(quantity)
        if price is not DEFAULT:
            self.app.shipment_price_var.set(price)
        self.app.shipment_reason_var.set(reason)

    def open_history(self):
        window = self.app.open_history("stock")
        self.pump()
        return window

    def select(self, window, identifier):
        window.tree.selection_set(str(identifier))
        self.pump()

    def pending_sale(self, quantity=2):
        self.store.ship("A", quantity, shipment_kind="SALE")
        return self.store.list_stock_history(kind="shipment").items[0].id

    def test_shipment_filter_follows_kind_and_precedes_buttons_without_gaps_or_overlap(self):
        window = self.open_history()
        parent = window.code_entry.master
        hidden_width = parent.winfo_reqwidth()
        hidden_button_x = window.search_button.winfo_rootx()
        lower_positions = [(widget.winfo_x(), widget.winfo_y()) for widget in
                           (window.date_start_entry, window.date_end_entry, window.pending_sales_check)]
        window.kind_var.set("出荷")
        self.pump()
        ordered = (window.kind_combo, window.shipment_kind_label, window.shipment_kind_combo,
                   window.search_button, window.refresh_button)
        for width in (1120, 900):
            window.geometry(f"{width}x560")
            self.pump()
            for widget in ordered:
                self.assertTrue(widget.winfo_viewable())
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                     window.winfo_rootx() + window.winfo_width())
                center = widget.winfo_rooty() + widget.winfo_height() / 2
                kind_center = window.kind_combo.winfo_rooty() + window.kind_combo.winfo_height() / 2
                self.assertLessEqual(abs(center - kind_center), 1)
            for left, right in zip(ordered, ordered[1:]):
                self.assertLessEqual(left.winfo_rootx() + left.winfo_width(), right.winfo_rootx())
            self.assertEqual([(widget.winfo_x(), widget.winfo_y()) for widget in
                              (window.date_start_entry, window.date_end_entry, window.pending_sales_check)],
                             lower_positions)
        window.geometry("1120x560")
        window.kind_var.set("入荷")
        self.pump()
        self.assertFalse(window.shipment_kind_label.winfo_ismapped())
        self.assertFalse(window.shipment_kind_combo.winfo_ismapped())
        self.assertEqual(parent.winfo_reqwidth(), hidden_width)
        self.assertEqual(window.search_button.winfo_rootx(), hidden_button_x)
        self.assertLessEqual(window.kind_combo.winfo_rootx() + window.kind_combo.winfo_width(),
                             window.search_button.winfo_rootx())

    def test_every_sales_draft_field_keeps_applied_page_selection_detail_and_price_input(self):
        for _ in range(55):
            self.pending_sale(quantity=1)
        window = self.open_history()
        window.kind_var.set("出荷")
        window.shipment_kind_var.set("販売")
        window.search_button.invoke()
        window.next_button.invoke()
        target = window.pager.items[0].id
        self.select(window, target)
        window.open_detail()
        window.confirm_price_var.set("777")

        def displayed_state():
            ids = window.tree.get_children()
            return (ids, tuple(window.tree.item(key, "values") for key in ids),
                    window.tree.selection(), window.pager.items, window.pager.filters,
                    window.pager.page_number, tuple(window.pager._cursors), window.pager._next_cursor,
                    window.page_var.get(), window.confirm_price_var.get(), window._sale_target_id,
                    window.confirm_price_button.state(), window.detail_window)

        before, database = displayed_state(), (self.database.read_bytes(), self.snapshot())
        with patch.object(window.pager, "_loader", wraps=window.pager._loader) as load, \
                patch.object(window.pager, "search", wraps=window.pager.search) as search:
            for variable, value, widget in (
                    (window.code_var, "B", window.code_entry),
                    (window.date_start_var, "2026-02-30", window.date_start_entry),
                    (window.date_end_var, "2026-01-01", window.date_end_entry),
                    (window.shipment_kind_var, "その他", window.shipment_kind_combo),
                    (window.pending_sales_var, True, window.pending_sales_check),
                    (window.kind_var, "入荷", window.kind_combo)):
                variable.set(value)
                self.pump()
                self.assertEqual(displayed_state(), before)
                self.assertTrue(window.detail_window.winfo_exists())
                widget.focus_force()
                self.pump()
                self.assertIs(window.focus_get(), widget)
                for state in (0, 0x20000):
                    widget.event_generate("<Return>", state=state)
                    widget.event_generate("<KeyRelease-Return>", state=state)
                    self.pump()
                    self.assertEqual(displayed_state(), before)
                    self.assertTrue(window.detail_window.winfo_exists())
            search.assert_not_called()
            load.assert_not_called()
        self.assertEqual((self.database.read_bytes(), self.snapshot()), database)

    def test_enter_on_actions_keeps_drafts_until_mouse_search_and_refresh(self):
        with patch("schema.current_timestamps", return_value=("2026-11-01", "2026-11-01T00:00:00Z")):
            for _ in range(55):
                self.pending_sale(quantity=1)
                self.store.ship("A", 1, shipment_kind="OTHER")
        window = self.open_history()

        def click(button):
            button.event_generate("<ButtonPress-1>", x=5, y=5)
            button.event_generate("<ButtonRelease-1>", x=5, y=5)
            self.pump()

        window.code_var.set("A")
        window.kind_var.set("出荷")
        window.shipment_kind_var.set("販売")
        self.pump()
        click(window.search_button)
        click(window.next_button)
        self.assertEqual(window.pager.page_number, 2)
        self.select(window, window.pager.items[0].id)
        window.open_detail()
        window.confirm_price_var.set("777")
        ids = window.tree.get_children()
        before = (ids, tuple(window.tree.item(key, "values") for key in ids), window.tree.selection(),
                  window.pager.items, window.pager.filters, window.pager.page_number,
                  tuple(window.pager._cursors), window.pager._next_cursor, window.page_var.get(),
                  window._sale_target_id, window.confirm_price_button.instate(["disabled"]))
        database = self.database.read_bytes(), self.snapshot()
        window.shipment_kind_var.set("その他")
        window.date_start_var.set("2026-11-01")
        window.date_end_var.set("2026-11-01")
        self.pump()
        detail = window.detail_window
        with patch.object(window.pager, "_loader", wraps=window.pager._loader) as load, \
                patch.object(window, "search", wraps=window.search) as search, \
                patch.object(window, "refresh", wraps=window.refresh) as refresh, \
                patch.object(self.store, "confirm_sale_price", wraps=self.store.confirm_sale_price) as confirm, \
                patch.object(self.store, "cancel_shipment", wraps=self.store.cancel_shipment) as cancel:
            for widget in (window.search_button, window.refresh_button, window.previous_button,
                           window.next_button, window.detail_button, window.cancel_button,
                           window.confirm_price_entry, window.confirm_price_button):
                widget.focus_force()
                self.pump()
                self.assertIs(window.focus_get(), widget)
                for state in (0, 0x20000):
                    widget.event_generate("<Return>", state=state)
                    widget.event_generate("<KeyRelease-Return>", state=state)
                    self.pump()
                    self.assertEqual((window.tree.get_children(),
                                      tuple(window.tree.item(key, "values")
                                            for key in window.tree.get_children()),
                                      window.tree.selection(), window.pager.items, window.pager.filters,
                                      window.pager.page_number, tuple(window.pager._cursors),
                                      window.pager._next_cursor, window.page_var.get(),
                                      window._sale_target_id,
                                      window.confirm_price_button.instate(["disabled"])), before)
                    self.assertEqual(window.confirm_price_var.get(), "777")
                    self.assertIs(window.detail_window, detail)
                    self.assertTrue(detail.winfo_exists())
            search.assert_not_called()
            refresh.assert_not_called()
            load.assert_not_called()
            confirm.assert_not_called()
            cancel.assert_not_called()
        click(window.search_button)
        applied = window.pager.filters
        self.assertEqual(applied, dict(product_code="A", kind="shipment", shipment_kind="OTHER",
                                       date_start="2026-11-01", date_end="2026-11-01",
                                       pending_sales_only=False))
        self.assertEqual(window.pager.page_number, 1)
        self.assertEqual(len(window.pager.items), 50)
        self.assertTrue(all(item.shipment_kind == "OTHER" for item in window.pager.items))
        self.assertEqual(window.tree.selection(), ())
        window.code_var.set("B")
        window.shipment_kind_var.set("販売")
        window.date_start_var.set("invalid")
        window.pending_sales_var.set(True)
        click(window.next_button)
        self.assertEqual(window.pager.page_number, 2)
        self.assertEqual(len(window.pager.items), 5)
        self.assertEqual(window.pager.filters, applied)
        click(window.previous_button)
        self.assertEqual(window.pager.page_number, 1)
        self.assertEqual(len(window.pager.items), 50)
        click(window.next_button)
        click(window.refresh_button)
        self.assertEqual(window.pager.page_number, 1)
        self.assertEqual(window.pager.filters, applied)
        self.assertEqual(len(window.pager.items), 50)
        self.assertEqual(window.code_var.get(), "B")
        self.assertEqual(window.shipment_kind_var.get(), "販売")
        self.assertEqual(window.date_start_var.get(), "invalid")
        self.assertTrue(window.pending_sales_var.get())
        self.assertEqual((self.database.read_bytes(), self.snapshot()), database)
        self.showerror.assert_not_called()

    def test_sales_search_and_summary_failures_preserve_applied_rows_and_pager(self):
        for _ in range(55):
            self.pending_sale(quantity=1)
        window = self.open_history()
        window.kind_var.set("出荷")
        window.shipment_kind_var.set("販売")
        window.search_button.invoke()
        window.next_button.invoke()
        target = window.pager.items[0].id
        self.select(window, target)
        window.open_detail()

        def displayed_state():
            return (window.tree.get_children(), window.tree.selection(), window.pager.items,
                    window.pager.filters, window.pager.page_number, tuple(window.pager._cursors),
                    window.pager._next_cursor, window.page_var.get(), window.detail_window)

        before = displayed_state()
        window.shipment_kind_var.set("その他")
        with patch.object(window.reader, "sales_summary", side_effect=sqlite3.OperationalError("summary failed")):
            self.assertFalse(window.search())
        self.assertEqual(displayed_state(), before)
        self.assertIn("履歴を取得できません", window.status_var.get())
        with patch.object(window.pager, "_loader", side_effect=sqlite3.OperationalError("history failed")):
            self.assertFalse(window.search())
        self.assertEqual(displayed_state(), before)
        window.date_start_var.set("2026-02-30")
        self.assertFalse(window.search())
        self.assertEqual(displayed_state(), before)
        self.assertIn("業務日付", window.status_var.get())
        self.assertTrue(window.detail_window.winfo_exists())
        self.assertEqual(self.showerror.call_count, 3)

    def test_sales_writes_use_displayed_ids_and_applied_filters_instead_of_drafts(self):
        for _ in range(55):
            self.pending_sale(quantity=1)
        self.store.ship("A", 1, shipment_kind="OTHER")
        window = self.open_history()
        window.code_var.set("A")
        window.kind_var.set("出荷")
        window.shipment_kind_var.set("販売")
        window.pending_sales_var.set(True)
        window.search_button.invoke()
        window.next_button.invoke()
        target = window.pager.items[0].id
        self.select(window, target)
        window.open_detail()
        original = tuple(self.store._connection.execute(
            "SELECT * FROM stock_movements WHERE id = ?", (target,)).fetchone())

        def edit_drafts():
            window.code_var.set("B")
            window.kind_var.set("入荷")
            window.shipment_kind_var.set("その他")
            window.date_start_var.set("invalid")

        applied = window.pager.filters
        edit_drafts()
        window.confirm_price_var.set("150")
        before = self.snapshot()
        window.confirm_price_button.invoke()
        self.pump()
        self.assertEqual(window.pager.filters, applied)
        self.assertEqual(window.pager.page_number, 2)
        self.assertNotIn(target, [item.id for item in window.pager.items])
        self.assertEqual(self.store.get_stock_history(target).sale_unit_price_yen, 150)
        for table in before.keys() - {"shipment_revisions"}:
            self.assertEqual(self.snapshot()[table], before[table], table)
        window.code_var.set("A")
        window.kind_var.set("出荷")
        window.shipment_kind_var.set("販売")
        window.date_start_var.set("")
        window.pending_sales_var.set(False)
        window.search_button.invoke()
        window.next_button.invoke()
        self.select(window, target)
        applied = window.pager.filters
        edit_drafts()
        window.confirm_price_var.set("180")
        window.confirm_price_button.invoke()
        self.pump()
        self.assertEqual(window.pager.filters, applied)
        self.assertEqual(window.pager.page_number, 2)
        self.assertEqual(window.tree.selection(), (str(target),))
        self.assertEqual(window.tree.item(str(target), "values")[-2:], ("180円", "180円"))
        self.assertIn("確定売上 180円", window.sales_summary_var.get())
        for table in before.keys() - {"shipment_revisions"}:
            self.assertEqual(self.snapshot()[table], before[table], table)
        stock_before = self.store.get_product("A").stock
        window.open_detail()
        detail = window.detail_window
        with patch.object(window, "_filters", side_effect=AssertionError("入力途中の条件は適用しない")):
            window.cancel_button.invoke()
        self.pump()
        self.assertFalse(detail.winfo_exists())
        self.assertEqual(window.pager.filters, applied)
        self.assertEqual(window.pager.page_number, 1)
        self.assertEqual(window.code_var.get(), "B")
        self.assertEqual(window.kind_var.get(), "入荷")
        self.assertEqual(window.date_start_var.get(), "invalid")
        self.assertEqual(self.store.get_product("A").stock, stock_before + 1)
        self.assertEqual(tuple(self.store._connection.execute(
            "SELECT * FROM stock_movements WHERE id = ?", (target,)).fetchone()), original)
        window.next_button.invoke()
        self.select(window, target)
        self.assertTrue(window._selected_movement().is_cancelled)
        self.assertEqual(window.tree.item(str(target), "values")[-2:], ("180円", "180円"))
        self.assertIn("確定売上 0円", window.sales_summary_var.get())
        self.showerror.assert_not_called()

    def test_shipment_filter_visibility_layout_enter_and_ime_registration(self):
        window = self.open_history()
        self.assertEqual(window.shipment_kind_var.get(), "すべて")
        self.assertEqual(tuple(window.shipment_kind_combo["values"]),
                         ("すべて", "販売", "補充用出荷（非販売）", "その他", "区分不明"))
        self.assertEqual(str(window.shipment_kind_combo["state"]), "readonly")
        self.assertFalse(window.shipment_kind_combo.winfo_ismapped())
        controls = window.filter_widgets
        button_positions = (window.search_button.winfo_x(), window.refresh_button.winfo_x())
        positions = [(widget.winfo_x(), widget.winfo_y(), widget.grid_info()["row"],
                      widget.grid_info()["column"]) for widget in controls]
        filter_height = window.code_entry.master.winfo_reqheight()
        window.kind_var.set("出荷")
        self.pump()
        self.assertTrue(window.shipment_kind_label.winfo_viewable())
        self.assertTrue(window.shipment_kind_combo.winfo_viewable())
        self.assertEqual(window.shipment_kind_label.cget("text"), "出荷区分")
        self.assertEqual(window.code_entry.master.winfo_reqheight(), filter_height)
        self.assertEqual([(widget.winfo_x(), widget.winfo_y(), widget.grid_info()["row"],
                           widget.grid_info()["column"]) for widget in controls], positions)
        self.assertGreater(window.search_button.winfo_x(), button_positions[0])
        self.assertGreater(window.refresh_button.winfo_x(), button_positions[1])
        for width in (1120, 900):
            window.geometry(f"{width}x560")
            self.pump()
            for widget in (window.shipment_kind_label, window.shipment_kind_combo):
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                     window.winfo_rootx() + window.winfo_width())
        window.geometry("1120x560")
        self.pump()
        registered = self.app.ime_input.entries
        self.assertIn(window.date_start_entry, registered)
        self.assertIn(window.date_end_entry, registered)
        self.assertIn(window.confirm_price_entry, registered)
        self.assertNotIn(window.shipment_kind_combo, registered)
        before = self.database.read_bytes(), self.snapshot()
        displayed = (window.tree.get_children(), window.pager.items, window.pager.filters,
                     window.pager.page_number, window.page_var.get())
        window.shipment_kind_combo.focus_force()
        self.pump()
        self.assertIs(window.focus_get(), window.shipment_kind_combo)
        escaped = []
        self.app.bind_all("<Return>", lambda _event: escaped.append(True))
        try:
            with patch.object(window.pager, "search", wraps=window.pager.search) as search, \
                    patch.object(self.store, "ship") as ship, \
                    patch.object(self.store, "confirm_sale_price") as confirm:
                for state in (0, 0x20000):
                    window.shipment_kind_combo.event_generate("<Return>", state=state)
                    window.shipment_kind_combo.event_generate("<KeyRelease-Return>", state=state)
                    self.pump()
                search.assert_not_called()
                self.assertEqual((window.tree.get_children(), window.pager.items, window.pager.filters,
                                  window.pager.page_number, window.page_var.get()), displayed)
                ship.assert_not_called()
                confirm.assert_not_called()
        finally:
            self.app.unbind_all("<Return>")
        self.assertEqual(escaped, [])
        self.assertEqual((self.database.read_bytes(), self.snapshot()), before)
        for kind in ("すべて", "初期在庫", "入荷", "在庫調整", "入荷取消・出荷取消"):
            window.shipment_kind_var.set("その他")
            window.kind_var.set(kind)
            self.pump()
            self.assertFalse(window.shipment_kind_combo.winfo_ismapped())
            self.assertFalse(window.shipment_kind_label.winfo_ismapped())
            self.assertNotIn("shipment_kind", window._filters())
            self.assertEqual((window.search_button.winfo_x(), window.refresh_button.winfo_x()),
                             button_positions)
        self.assertEqual(len(self.app._history_windows), 1)

    def test_shipment_category_search_and_combinations_preserve_database_and_cancelled_rows(self):
        self.store.receive("B", bottles=10)
        records = []
        for kind, code, day, price, cancelled in (
                ("SALE", "A", "2026-11-01", None, False),
                ("SALE", "B", "2026-11-01", 50, False),
                ("SALE", "A", "2026-11-02", 200, False),
                ("VENDING_RESTOCK", "A", "2026-11-01", None, False),
                ("OTHER", "A", "2026-11-01", None, False),
                ("OTHER", "A", "2026-11-01", None, True)):
            with patch("schema.current_timestamps", return_value=(day, day + "T00:00:00Z")):
                self.store.ship(code, 2, shipment_kind=kind, sale_unit_price_yen=price)
            identifier = self.store.list_stock_history(kind="shipment").items[0].id
            if cancelled:
                self.store.cancel_shipment(identifier)
            records.append((identifier, kind, code, day, price, cancelled))
        with self.store._connection as connection:
            unknown = connection.execute("""INSERT INTO stock_movements
                (product_code, product_revision_id, kind, quantity_delta, business_date, recorded_at)
                SELECT product_code, id, 'shipment', -2, '2026-11-01', '2026-11-01T00:00:00Z'
                FROM product_revisions WHERE product_code = 'A' ORDER BY id DESC LIMIT 1""").lastrowid
            connection.execute("UPDATE products SET stock = stock - 2 WHERE code = 'A'")
        records.append((unknown, "UNKNOWN", "A", "2026-11-01", None, False))
        before = self.database.read_bytes(), self.snapshot()
        window = self.open_history()
        window.kind_var.set("出荷")
        for label, category in window.shipment_kind_values.items():
            with self.subTest(category=category):
                window.shipment_kind_var.set(label)
                window.search_button.invoke()
                expected = [row[0] for row in records if category is None or row[1] == category]
                self.assertEqual(window.tree.get_children(), tuple(str(key) for key in sorted(expected, reverse=True)))
                self.assertEqual([item.id for item in window.pager.items], sorted(expected, reverse=True))
                self.assertEqual(window.pager.page_number, 1)
                self.assertFalse(window.pager.has_next)
                for item in window.pager.items:
                    if item.is_cancelled:
                        self.assertEqual(window.tree.set(str(item.id), "cancelled"), "取消済み")
                        self.assertIn("cancelled_original", window.tree.item(str(item.id), "tags"))
                if category == "UNKNOWN":
                    self.assertEqual(window.tree.set(str(unknown), "shipment_kind"), "区分不明")
                    self.select(window, unknown)
                    window.open_detail()
                    self.assertIn(("出荷区分", "区分不明"), window.detail_window.fields)
        window.code_var.set("A")
        window.date_start_var.set("2026-11-01")
        window.date_end_var.set("2026-11-01")
        for label, category in window.shipment_kind_values.items():
            for pending in (False, True):
                window.shipment_kind_var.set(label)
                window.pending_sales_var.set(pending)
                window.search_button.invoke()
                expected = [identifier for identifier, kind, code, day, price, cancelled in records
                            if code == "A" and day == "2026-11-01"
                            and (category is None or kind == category)
                            and (not pending or kind == "SALE" and price is None and not cancelled)]
                self.assertEqual([item.id for item in window.pager.items], sorted(expected, reverse=True))
                self.assertEqual(window.code_var.get(), "A")
                self.assertEqual(window.date_end_var.get(), "2026-11-01")
                self.assertEqual(window.pending_sales_var.get(), pending)
        window.pending_sales_var.set(False)
        window.date_start_var.set("")
        window.date_end_var.set("")
        for kind, category in (("入荷", "receipt"), ("在庫調整", "adjustment"), ("すべて", None)):
            window.kind_var.set(kind)
            window.search_button.invoke()
            expected = self.store.list_stock_history(product_code="A", kind=category, exclude_reversals=True)
            self.assertEqual(window.pager.items, expected.items)
        self.assertEqual((self.database.read_bytes(), self.snapshot()), before)
        self.showerror.assert_not_called()

    def test_shipment_category_pages_keep_filters_and_only_search_restarts_at_first_page(self):
        expected = []
        with patch("schema.current_timestamps", return_value=("2026-11-01", "2026-11-01T00:00:00Z")):
            for _ in range(101):
                expected.append(self.pending_sale(quantity=1))
                self.store.ship("A", 1, shipment_kind="OTHER")
        expected.reverse()
        before = self.database.read_bytes(), self.snapshot()
        window = self.open_history()
        window.kind_var.set("出荷")
        window.shipment_kind_var.set("販売")
        window.code_var.set("A")
        window.date_start_var.set("2026-11-01")
        window.date_end_var.set("2026-11-01")
        window.pending_sales_var.set(True)
        window.search_button.invoke()
        filters = window.pager.filters
        for number, identifiers in enumerate((expected[:50], expected[50:100], expected[100:]), 1):
            self.assertEqual(window.pager.page_number, number)
            self.assertEqual(window.pager.filters, filters)
            self.assertEqual(window.tree.get_children(), tuple(str(key) for key in identifiers))
            self.assertEqual([item.id for item in window.pager.items], identifiers)
            self.assertEqual(window.pager.has_next, number < 3)
            if number < 3:
                window.next_button.invoke()
        window.previous_button.invoke()
        self.assertEqual(window.tree.get_children(), tuple(str(key) for key in expected[50:100]))
        displayed_ids = window.tree.get_children()
        displayed_items = window.pager.items
        displayed_cursor = window.pager._next_cursor
        with patch.object(window.pager, "_loader", wraps=window.pager._loader) as load:
            window.shipment_kind_var.set("その他")
            load.assert_not_called()
            self.assertEqual(window.tree.get_children(), displayed_ids)
            self.assertEqual(window.pager.items, displayed_items)
            self.assertEqual(window.pager.filters, filters)
            self.assertEqual(window.pager._next_cursor, displayed_cursor)
            self.assertEqual(window.pager.page_number, 2)
            window.search_button.invoke()
            self.assertEqual(window.pager.items, ())
            self.assertEqual(window.pager.page_number, 1)
            self.assertFalse(window.pager.has_previous)
            self.assertEqual(window.code_var.get(), "A")
            self.assertTrue(window.pending_sales_var.get())
            self.assertEqual(window.pager.filters["shipment_kind"], "OTHER")
        window.pending_sales_var.set(False)
        window.search_button.invoke()
        self.assertEqual(len(window.pager.items), 50)
        window.next_button.invoke()
        window.refresh_button.invoke()
        self.assertEqual(window.pager.page_number, 1)
        self.assertEqual(window.pager.filters["shipment_kind"], "OTHER")
        self.assertEqual((self.database.read_bytes(), self.snapshot()), before)

    def test_filtered_sales_still_confirm_change_price_and_cancel_on_later_page(self):
        for _ in range(55):
            self.pending_sale(quantity=1)
        self.store.ship("A", 1, shipment_kind="OTHER")
        window = self.open_history()
        window.kind_var.set("出荷")
        window.shipment_kind_var.set("販売")
        window.pending_sales_var.set(True)
        window.search_button.invoke()
        window.next_button.invoke()
        target = window.pager.items[0].id
        self.select(window, target)
        window.confirm_price_var.set("150")
        before = self.snapshot()
        window.confirm_price_button.invoke()
        self.pump()
        self.assertEqual(window.pager.page_number, 2)
        self.assertNotIn(target, [item.id for item in window.pager.items])
        for table in before.keys() - {"shipment_revisions"}:
            self.assertEqual(self.snapshot()[table], before[table], table)
        window.pending_sales_var.set(False)
        window.search_button.invoke()
        window.next_button.invoke()
        self.select(window, target)
        window.confirm_price_var.set("180")
        window.confirm_price_button.invoke()
        self.pump()
        self.assertEqual(window.pager.page_number, 2)
        self.assertEqual(window.tree.selection(), (str(target),))
        self.assertEqual(window.tree.item(str(target), "values")[-2:], ("180円", "180円"))
        self.assertIn("確定売上 180円", window.sales_summary_var.get())
        for table in before.keys() - {"shipment_revisions"}:
            self.assertEqual(self.snapshot()[table], before[table], table)
        window.cancel_button.invoke()
        self.pump()
        self.assertEqual(window.pager.page_number, 1)
        self.assertEqual(window.pager.filters["shipment_kind"], "SALE")
        window.next_button.invoke()
        self.select(window, target)
        self.assertTrue(window._selected_movement().is_cancelled)
        self.assertEqual(window.tree.set(str(target), "cancelled"), "取消済み")
        self.assertEqual(window.tree.item(str(target), "values")[-2:], ("180円", "180円"))
        self.assertTrue(window.confirm_price_button.instate(["disabled"]))
        window.open_detail()
        self.assertIn(("出荷区分", "販売"), window.detail_window.fields)
        self.assertEqual(self.store.get_stock_history(target).shipment_revision_no, 2)
        self.assertIn("確定売上 0円", window.sales_summary_var.get())
        self.showerror.assert_not_called()

    def test_master_price_register_zero_change_clear_and_show_history(self):
        self.app.new_product()
        for variable, value in ((self.app.code_var, "C"), (self.app.name_var, "商品"),
                                (self.app.case_size_var, "1"), (self.app.reorder_point_var, "0")):
            variable.set(value)
        self.app.save_button.invoke()
        self.assertIsNone(self.store.get_product("C").sale_unit_price_yen)
        for value, expected in (("0", 0), ("200", 200), ("", None)):
            self.app.master_price_var.set(value)
            self.app.save_button.invoke()
            self.assertEqual(self.store.get_product("C").sale_unit_price_yen, expected)
            self.assertEqual(self.app.master_price_var.get(), value)
        window = self.app.open_history("product")
        self.pump()
        identifier = self.store.list_product_history("C").items[0].id
        self.select(window, identifier)
        window.detail_button.invoke()
        self.assertIn(("変更前の販売単価（税込円/個）", "200"), window.detail_window.fields)

    def test_zero_price_can_be_registered_directly(self):
        self.app.new_product()
        for variable, value in ((self.app.code_var, "ZERO"), (self.app.name_var, "0円商品"),
                                (self.app.case_size_var, "1"), (self.app.reorder_point_var, "0"),
                                (self.app.master_price_var, "0")):
            variable.set(value)
        self.app.save_button.invoke()
        self.assertEqual(self.store.get_product("ZERO").sale_unit_price_yen, 0)
        self.assertEqual(self.app.master_price_var.get(), "0")

    def test_master_default_override_explicit_blank_and_zero_are_persisted_without_master_change(self):
        for value, expected in ((DEFAULT, 150), ("200", 200), ("", None), ("0", 0)):
            with self.subTest(price=repr(value)):
                self.fill_shipment(price=value)
                if value is DEFAULT:
                    self.assertEqual(self.app.shipment_price_var.get(), "150")
                with patch.object(self.store, "ship", wraps=self.store.ship) as ship:
                    self.app.ship_button.invoke()
                    ship.assert_called_once_with("A", "2", shipment_kind="SALE",
                                                 sale_unit_price_yen=expected, other_reason=None)
                movement = self.store.list_stock_history(kind="shipment").items[0]
                self.assertEqual(movement.sale_unit_price_yen, expected)
                self.assertEqual(self.store.get_product("A").sale_unit_price_yen, 150)
                self.assertEqual(self.app.ship_quantity_var.get(), "")
        self.assertEqual(self.store.get_product("A").stock, 992)

    def test_non_sale_clears_hidden_fields_and_records_only_other_reason(self):
        self.fill_shipment(price="200")
        self.app.shipment_kind_var.set(SHIPMENT_KINDS["VENDING_RESTOCK"])
        self.assertEqual(self.app.shipment_price_var.get(), "")
        self.app.shipment_price_var.set("999")  # hidden stale input must not be used
        self.app.shipment_reason_var.set("古い理由")
        self.app.ship_button.invoke()
        movement = self.store.list_stock_history(kind="shipment").items[0]
        self.assertIsNone(movement.sale_unit_price_yen)
        self.assertIsNone(movement.other_reason)
        self.fill_shipment(kind="OTHER", reason="展示")
        self.app.ship_button.invoke()
        movement = self.store.list_stock_history(kind="shipment").items[0]
        self.assertEqual(movement.other_reason, "展示")
        self.assertEqual(self.store.sales_summary()["pending_count"], 0)

    def test_missing_category_invalid_price_and_insufficient_stock_are_japanese_and_atomic(self):
        for kind, price, quantity in (("", "", "2"), ("販売", "-1", "2"), ("販売", "10", "1001")):
            self.app.shipment_kind_var.set(kind)
            self.app.ship_quantity_var.set(quantity)
            self.app.shipment_price_var.set(price)
            before = self.snapshot()
            self.app.ship_button.invoke()
            self.assertEqual(self.snapshot(), before)
            self.assertTrue(any(text in self.showerror.call_args.args[1] for text in ("出荷区分", "販売単価", "在庫")))
        self.app.shipment_price_var.set("0")
        self.app.ship_quantity_var.set("2")
        self.app.ship_button.invoke()
        self.assertIn("出荷しました", self.app.status_var.get())
        self.assertEqual(self.store.get_product("A").stock, 998)

    def test_reentry_repeated_save_and_double_click_do_not_duplicate(self):
        self.fill_shipment()
        original = self.store.ship

        def reenter(*args, **kwargs):
            self.assertTrue(self.app.ship_button.instate(["disabled"]))
            self.app.ship_stock()
            self.app.request_close()
            return original(*args, **kwargs)

        with patch.object(self.store, "ship", side_effect=reenter) as ship:
            self.app.ship_button.invoke()
            self.app.ship_stock()
            self.app.ship_button.invoke()
            ship.assert_called_once()
        self.app.deiconify()
        self.fill_shipment()
        self.pump()
        for _ in range(2):
            self.app.ship_button.event_generate("<ButtonPress-1>", x=5, y=5)
            self.app.ship_button.event_generate("<ButtonRelease-1>", x=5, y=5)
            self.pump()
        self.assertEqual(len(self.store.list_stock_history(kind="shipment").items), 2)

    def test_unknown_commit_response_blocks_replay_after_edits_and_refresh(self):
        self.fill_shipment()
        original = self.store.ship

        def lose_response(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("saved response lost")

        with patch.object(self.store, "ship", side_effect=lose_response) as ship:
            self.app.ship_button.invoke()
            self.assertIn("保存結果を確認できません", self.showerror.call_args.args[1])
            self.app.refresh_products(preferred_code="A")
            self.fill_shipment(price="300")
            self.app.ship_stock()
            ship.assert_called_once()
        self.assertTrue(self.app.ship_button.instate(["disabled"]))
        self.assertEqual(self.store.get_product("A").stock, 998)

    def test_post_commit_display_failure_blocks_replay(self):
        self.fill_shipment()
        with patch.object(self.app, "_show_product", side_effect=tk.TclError("display failed")):
            self.app.ship_button.invoke()
        self.assertIn("出荷保存は完了", self.showerror.call_args.args[1])
        self.assertTrue(self.app.ship_button.instate(["disabled"]))
        with patch.object(self.store, "ship") as ship:
            self.app.ship_stock()
            ship.assert_not_called()
        self.assertEqual(self.store.get_product("A").stock, 998)

    def test_post_commit_refresh_false_blocks_replay_even_when_input_changes(self):
        self.fill_shipment()
        with patch.object(self.app, "refresh_after_stock_change", return_value=False):
            self.app.ship_button.invoke()
        self.fill_shipment(price="200")
        with patch.object(self.store, "ship") as ship:
            self.app.ship_stock()
            ship.assert_not_called()
        self.assertTrue(self.app.ship_button.instate(["disabled"]))
        self.assertIn("出荷保存は完了", self.app.status_var.get())

    def test_confirmation_selection_change_before_event_delivery_never_uses_old_price(self):
        first, second = self.pending_sale(), self.pending_sale()
        window = self.open_history()
        self.select(window, first)
        window.confirm_price_var.set("300")
        window.tree.selection_set(str(second))
        with patch.object(self.store, "confirm_sale_price") as confirm:
            window.confirm_selected_sale()
            confirm.assert_not_called()
        self.pump()
        self.assertEqual(window.confirm_price_var.get(), "")

    def test_confirmed_sale_can_be_edited_repeatedly_with_latest_values_and_preserved_inventory(self):
        self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=150)
        identifier = self.store.list_stock_history(kind="shipment").items[0].id
        window = self.open_history()
        self.select(window, identifier)
        self.assertEqual(window.confirm_price_var.get(), "150")
        self.assertEqual(window.confirm_price_button.cget("text"), "単価を変更")
        self.assertFalse(window.confirm_price_entry.instate(["disabled"]))
        before = self.snapshot()
        for price, revision in ((180, 1), (200, 2), (0, 3), (100, 4)):
            window.confirm_price_var.set(str(price))
            with patch.object(self.store, "confirm_sale_price", wraps=self.store.confirm_sale_price) as confirm:
                window.confirm_price_button.invoke()
                window.confirm_selected_sale()
                confirm.assert_called_once_with(identifier, expected_revision_no=revision-1, sale_unit_price_yen=price)
            self.pump()
            self.assertEqual(window.tree.selection(), (str(identifier),))
            self.assertEqual(window.confirm_price_var.get(), str(price))
            self.assertEqual(window.tree.item(str(identifier), "values")[-2:], (f"{price}円", f"{price}円"))
            self.assertIn(f"確定売上 {price}円", window.sales_summary_var.get())
            self.assertEqual(self.store.get_stock_history(identifier).shipment_revision_no, revision)
            for table in before.keys() - {"shipment_revisions"}:
                self.assertEqual(self.snapshot()[table], before[table], table)
        previous = self.snapshot()
        window.confirm_price_var.set("")
        window.confirm_price_button.invoke()
        self.assertIn("販売単価を入力", window.status_var.get())
        window.confirm_price_var.set("100")
        window.confirm_price_button.invoke()
        self.assertIn("同じ", window.status_var.get())
        self.assertEqual(self.snapshot(), previous)
        window.pending_sales_var.set(True)
        window.search()
        self.assertEqual(window.tree.get_children(), ())
        self.assertTrue(window.confirm_price_button.instate(["disabled"]))
        window.pending_sales_var.set(False)
        window.search()
        self.select(window, identifier)
        self.assertEqual(window.confirm_price_var.get(), "100")

    def test_same_price_save_validates_api_without_adding_revisions(self):
        for price in (150, 0):
            with self.subTest(price=price):
                self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=price)
                identifier = self.store.list_stock_history(kind="shipment").items[0].id
                window = self.open_history()
                window.search()
                self.select(window, identifier)
                self.assertEqual(window.confirm_price_var.get(), str(price))
                before = self.snapshot()
                summary = window.sales_summary_var.get()
                statements = []
                self.store._connection.set_trace_callback(statements.append)
                try:
                    with patch.object(self.store, "confirm_sale_price", wraps=self.store.confirm_sale_price) as confirm:
                        window.confirm_price_button.invoke()
                        confirm.assert_called_once_with(identifier, expected_revision_no=0, sale_unit_price_yen=price)
                finally:
                    self.store._connection.set_trace_callback(None)
                self.assertEqual(statements[0], "BEGIN IMMEDIATE")
                self.assertIn("COMMIT", statements)
                self.assertNotIn("ROLLBACK", statements)
                self.assertFalse(any(sql.startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements))
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(window.sales_summary_var.get(), summary)
                self.assertEqual(window.tree.selection(), (str(identifier),))
                self.assertIn("変更はありません", window.status_var.get())
                self.assertNotIn("変更しました", window.status_var.get())
                self.showerror.assert_not_called()
                self.showinfo.assert_not_called()

    def test_same_displayed_price_detects_other_connection_revision_conflict(self):
        self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=150)
        identifier = self.store.list_stock_history(kind="shipment").items[0].id
        window = self.open_history()
        self.select(window, identifier)
        with closing(InventoryStore(self.database)) as other:
            other.confirm_sale_price(identifier, expected_revision_no=0, sale_unit_price_yen=180)
        self.assertEqual(window._selected_movement().shipment_revision_no, 0)
        self.assertEqual(window.confirm_price_var.get(), "150")
        before = self.snapshot()
        with patch.object(self.store, "confirm_sale_price", wraps=self.store.confirm_sale_price) as confirm:
            window.confirm_price_button.invoke()
            self.assertIn("更新されています", window.status_var.get())
            self.assertIn("再取得", window.status_var.get())
            self.assertNotIn("変更はありません", window.status_var.get())
            self.assertNotIn("変更しました", window.status_var.get())
            self.assertEqual(window.tree.get_children(), ())
            window.confirm_selected_sale()
            confirm.assert_called_once_with(identifier, expected_revision_no=0, sale_unit_price_yen=150)
        self.showerror.assert_called_once()
        self.showinfo.assert_not_called()
        self.assertEqual(self.snapshot(), before)
        latest = self.store.get_stock_history(identifier)
        self.assertEqual((latest.sale_unit_price_yen, latest.shipment_revision_no), (180, 1))
        self.assertTrue(window.search())
        self.select(window, identifier)
        self.assertEqual(window.confirm_price_var.get(), "180")
        self.assertEqual(self.snapshot(), before)

    def test_same_displayed_price_detects_other_connection_cancellation(self):
        self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=150)
        identifier = self.store.list_stock_history(kind="shipment").items[0].id
        window = self.open_history()
        self.select(window, identifier)
        with closing(InventoryStore(self.database)) as other:
            other.cancel_shipment(identifier)
        self.assertFalse(window._selected_movement().is_cancelled)
        self.assertEqual(window.confirm_price_var.get(), "150")
        before = self.snapshot()
        with patch.object(self.store, "confirm_sale_price", wraps=self.store.confirm_sale_price) as confirm:
            window.confirm_price_button.invoke()
            self.assertIn("取消済み", window.status_var.get())
            self.assertNotIn("変更はありません", window.status_var.get())
            self.assertNotIn("変更しました", window.status_var.get())
            confirm.assert_called_once_with(identifier, expected_revision_no=0, sale_unit_price_yen=150)
        self.showerror.assert_called_once()
        self.showinfo.assert_not_called()
        self.assertEqual(self.snapshot(), before)
        latest = self.store.get_stock_history(identifier)
        self.assertTrue(latest.is_cancelled)
        self.assertEqual((latest.sale_unit_price_yen, latest.shipment_revision_no), (150, 0))
        self.assertTrue(window.search())
        self.select(window, identifier)
        self.assertTrue(window.confirm_price_button.instate(["disabled"]))
        self.assertEqual(self.snapshot(), before)

    def test_confirmed_price_change_response_loss_and_display_failure_block_replay_after_edits(self):
        for failure in ("response", "display"):
            with self.subTest(failure=failure):
                self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=150)
                identifier = self.store.list_stock_history(kind="shipment").items[0].id
                window = self.open_history()
                window.search()
                self.select(window, identifier)
                window.confirm_price_var.set("180")
                original = self.store.confirm_sale_price

                def lose_response(*args, **kwargs):
                    original(*args, **kwargs)
                    raise OSError("price change response lost")

                owner, name = ((self.store, "confirm_sale_price") if failure == "response"
                               else (window, "reload_after_stock_change"))
                effect = lose_response if failure == "response" else tk.TclError("display failed")
                with patch.object(owner, name, side_effect=effect):
                    window.confirm_price_button.invoke()
                self.assertIn("保存結果を確認できません" if failure == "response" else "単価変更は完了",
                              window.status_var.get())
                before = self.snapshot()
                window.confirm_price_var.set("200")
                window.search()
                self.select(window, identifier)
                with patch.object(self.store, "confirm_sale_price") as confirm:
                    window.confirm_selected_sale()
                    confirm.assert_not_called()
                self.assertTrue(window.confirm_price_button.instate(["disabled"]))
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.store.get_stock_history(identifier).sale_unit_price_yen, 180)

    def test_confirmed_price_change_keeps_selected_row_on_later_page(self):
        for _ in range(55):
            self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=150)
        window = self.open_history()
        window.next_page()
        identifier = window.pager.items[0].id
        self.select(window, identifier)
        window.confirm_price_var.set("180")
        window.confirm_price_button.invoke()
        self.pump()
        self.assertEqual(window.pager.page_number, 2)
        self.assertEqual(window.tree.selection(), (str(identifier),))
        self.assertEqual(window.confirm_price_var.get(), "180")
        self.assertEqual(window.tree.item(str(identifier), "values")[-2:], ("180円", "180円"))
        self.assertIn("確定売上 8,280円", window.sales_summary_var.get())

    def test_confirmed_price_controls_reject_other_rows_and_prevent_enter_reentry_and_stale_selection(self):
        self.app.deiconify()
        self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=0)
        first = self.store.list_stock_history(kind="shipment").items[0].id
        second = self.pending_sale()
        for kind in ("OTHER", "VENDING_RESTOCK"):
            self.store.ship("A", 1, shipment_kind=kind)
        cancelled = self.pending_sale()
        self.store.cancel_shipment(cancelled)
        window = self.open_history()
        for item in window.pager.items:
            if item.shipment_kind != "SALE" or item.is_cancelled:
                self.select(window, item.id)
                self.assertTrue(window.confirm_price_entry.instate(["disabled"]))
                self.assertTrue(window.confirm_price_button.instate(["disabled"]))
                with patch.object(self.store, "confirm_sale_price") as confirm:
                    window.confirm_selected_sale()
                    confirm.assert_not_called()
        self.select(window, first)
        self.assertEqual(window.confirm_price_var.get(), "0")
        before = self.snapshot()
        window.confirm_price_var.set("")
        window.confirm_price_button.invoke()
        self.assertEqual(self.snapshot(), before)
        self.assertIn("販売単価を入力", window.status_var.get())
        window.confirm_price_var.set("100")
        window.tree.selection_set(str(second))
        with patch.object(self.store, "confirm_sale_price") as confirm:
            window.confirm_selected_sale()
            confirm.assert_not_called()
        self.pump()
        self.assertEqual(window.confirm_price_var.get(), "")
        self.assertEqual(window.confirm_price_button.cget("text"), "単価を確定")
        self.select(window, first)
        window.confirm_price_var.set("100")
        with patch.object(self.store, "confirm_sale_price") as confirm:
            for widget in (window.confirm_price_entry, window.confirm_price_button):
                widget.focus_force()
                self.pump()
                for state in (0, 0x20000):
                    widget.event_generate("<Return>", state=state)
                    widget.event_generate("<KeyRelease-Return>", state=state)
                    self.pump()
            confirm.assert_not_called()
        controller = self.app.ime_input
        window.confirm_price_entry.focus_force()
        self.pump()
        controller.sync()
        self.assertFalse(controller.backend.opened)
        window.code_entry.focus_force()
        self.pump()
        controller.sync()
        self.assertTrue(controller.backend.opened)
        original = self.store.confirm_sale_price

        def reenter(*args, **kwargs):
            self.assertTrue(window.confirm_price_button.instate(["disabled"]))
            window.confirm_selected_sale()
            return original(*args, **kwargs)

        with patch.object(self.store, "confirm_sale_price", side_effect=reenter) as confirm:
            window.confirm_price_button.invoke()
            confirm.assert_called_once_with(first, expected_revision_no=0, sale_unit_price_yen=100)
        self.assertEqual(self.store.get_stock_history(first).shipment_revision_no, 1)

    def test_summary_read_failure_is_not_displayed_as_zero_or_success(self):
        window = self.open_history()
        with patch.object(window.reader, "sales_summary", side_effect=OSError("read failed")):
            self.assertFalse(window.search())
        self.assertIn("取得できません", window.sales_summary_var.get())
        self.assertIn("履歴を取得できません", window.status_var.get())
        self.assertTrue(window.search())
        self.assertIn("確定売上 0円", window.sales_summary_var.get())

    def test_pending_filter_confirmation_zero_and_summary_preserve_original_and_other_sales(self):
        identifier = self.pending_sale()
        self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=50)
        window = self.open_history()
        self.assertIn("確定売上 50円", window.sales_summary_var.get())
        self.assertIn("未確定 1件・2個", window.sales_summary_var.get())
        window.pending_sales_var.set(True)
        window.search_button.invoke()
        self.assertEqual(window.tree.get_children(), (str(identifier),))
        self.select(window, identifier)
        before = self.snapshot()
        window.confirm_price_var.set("0")
        with patch.object(self.store, "confirm_sale_price", wraps=self.store.confirm_sale_price) as confirm:
            window.confirm_price_button.invoke()
            confirm.assert_called_once_with(identifier, expected_revision_no=0, sale_unit_price_yen=0)
            window.confirm_selected_sale()
            confirm.assert_called_once()
        self.assertEqual(window.tree.get_children(), ())
        self.assertIn("未確定 0件・0個", window.sales_summary_var.get())
        self.assertIn("在庫は変更していません", window.status_var.get())
        after = self.snapshot()
        for table in before.keys() - {"shipment_revisions"}:
            self.assertEqual(before[table], after[table], table)

    def test_confirmation_input_error_recovers_and_old_error_is_replaced(self):
        identifier = self.pending_sale()
        window = self.open_history()
        self.select(window, identifier)
        before = self.snapshot()
        window.confirm_price_button.invoke()
        self.assertIn("販売単価を入力", window.status_var.get())
        self.assertEqual(self.snapshot(), before)
        window.confirm_price_var.set("300")
        window.confirm_price_button.invoke()
        self.assertIn("300円に確定しました", window.status_var.get())
        self.assertNotIn("入力", window.status_var.get())

    def test_concurrent_confirmation_and_cancellation_are_rechecked_by_api(self):
        for cancellation in (False, True):
            identifier = self.pending_sale()
            window = self.open_history()
            window.search()
            self.select(window, identifier)
            if cancellation:
                self.store.cancel_shipment(identifier)
            else:
                self.store.confirm_sale_price(identifier, expected_revision_no=0, sale_unit_price_yen=10)
            before = self.snapshot()
            window.confirm_price_var.set("20")
            window.confirm_price_button.invoke()
            self.assertEqual(self.snapshot(), before)
            self.assertIn("取消済み" if cancellation else "更新されています", window.status_var.get())

    def test_confirmation_response_loss_and_display_failure_never_replay(self):
        for failure in ("response", "display"):
            identifier = self.pending_sale()
            window = self.open_history()
            window.search()
            self.select(window, identifier)
            window.confirm_price_var.set("10")
            original = self.store.confirm_sale_price

            def lose_response(*args, **kwargs):
                original(*args, **kwargs)
                raise OSError("confirmation response lost")

            owner, name = (self.store, "confirm_sale_price") if failure == "response" else (window, "reload_after_stock_change")
            effect = lose_response if failure == "response" else tk.TclError("display failed")
            with patch.object(owner, name, side_effect=effect):
                window.confirm_price_button.invoke()
            self.assertIn("保存結果を確認できません" if failure == "response" else "単価確定は完了", window.status_var.get())
            with patch.object(self.store, "confirm_sale_price") as confirm:
                window.confirm_selected_sale()
                confirm.assert_not_called()
            self.assertEqual(self.store.get_stock_history(identifier).shipment_revision_no, 1)

    def test_monthly_summary_ignores_listing_filters_and_fifty_row_page_limit(self):
        for _ in range(55):
            self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=10)
        self.pending_sale(3)
        window = self.open_history()
        self.assertEqual(len(window.tree.get_children()), 50)
        self.assertIn("確定売上 550円", window.sales_summary_var.get())
        window.code_var.set("B")
        window.search()
        self.assertEqual(window.tree.get_children(), ())
        self.assertIn("確定売上 550円", window.sales_summary_var.get())
        self.assertIn("未確定 1件・3個", window.sales_summary_var.get())

    @patch("schema.current_timestamps", return_value=("2026-11-14", "2026-11-14T00:00:00Z"))
    def test_multi_product_monthly_gui_summary_matches_api_and_later_confirmation(self, _clock):
        self.store.receive("B", bottles=1000)

        def ship(code, day, quantity, **fields):
            with patch("schema.current_timestamps", return_value=(day, day + "T01:00:00Z")):
                self.store.ship(code, quantity, **fields)
            return self.store.list_stock_history(kind="shipment", limit=1).items[0].id

        sales = [("A", "2026-11-01", 3, 125), ("B", "2026-11-02", 4, 275),
                 ("A", "2026-11-03", 2, 0), ("B", "2026-11-04", 3, 0),
                 ("A", "2026-10-30", 2, 30), ("B", "2026-10-31", 3, 40)]
        sales += [("A" if index % 2 == 0 else "B", "2026-11-05", 1 + index % 2, 10 + index % 2)
                  for index in range(55)]
        confirmed_ids = [ship(code, day, quantity, shipment_kind="SALE", sale_unit_price_yen=price)
                         for code, day, quantity, price in sales]
        pending = [("A", "2026-11-06", 5), ("B", "2026-11-07", 7), ("B", "2026-10-31", 11)]
        pending_ids = [ship(code, day, quantity, shipment_kind="SALE") for code, day, quantity in pending]
        for code in ("A", "B"):
            for kind in ("VENDING_RESTOCK", "OTHER"):
                ship(code, "2026-11-08", 13, shipment_kind=kind)
            for price in (999, None):
                identifier = ship(code, "2026-11-09", 9, shipment_kind="SALE", sale_unit_price_yen=price)
                self.store.cancel_shipment(identifier)
        window = self.open_history()
        self.assertEqual(len(window.tree.get_children()), 50)
        self.assertNotIn(str(confirmed_ids[0]), window.tree.get_children())

        def assert_summary(month):
            total = sum(quantity * price for _, day, quantity, price in sales if day[:7] == month)
            count = sum(day[:7] == month for _, day, _ in pending)
            quantity = sum(quantity for _, day, quantity in pending if day[:7] == month)
            expected = dict(month=month, total_yen=total, pending_count=count, pending_quantity=quantity)
            self.assertEqual(self.store.sales_summary(month), expected)
            self.assertEqual(window.reader.sales_summary(month), expected)
            self.assertEqual(window.sales_summary_var.get(),
                             f"{month} 全商品：確定売上 {total:,}円 ／ 未確定 {count}件・{quantity}個")

        assert_summary("2026-11")
        window.code_var.set("B")
        window.pending_sales_var.set(True)
        self.assertTrue(window.search())
        self.assertEqual(set(window.tree.get_children()), {str(pending_ids[1]), str(pending_ids[2])})
        assert_summary("2026-11")
        # Confirm an October sale in November through the real GUI action.
        self.select(window, pending_ids[2])
        window.confirm_price_var.set("50")
        window.confirm_price_button.invoke()
        code, day, quantity = pending.pop()
        sales.append((code, day, quantity, 50))
        self.assertEqual(self.store.get_stock_history(pending_ids[2]).shipment_revision_no, 1)
        assert_summary("2026-11")
        with patch("schema.current_timestamps", return_value=("2026-10-31", "2026-10-31T23:00:00Z")):
            self.assertTrue(window.search())
            assert_summary("2026-10")
        window.code_var.set("A")
        self.assertTrue(window.search())
        self.select(window, pending_ids[0])
        window.confirm_price_var.set("0")
        window.confirm_price_button.invoke()
        code, day, quantity = pending.pop(0)
        sales.append((code, day, quantity, 0))
        self.assertEqual(self.store.get_stock_history(pending_ids[0]).sale_unit_price_yen, 0)
        assert_summary("2026-11")
        self.assertEqual(window.tree.get_children(), ())

    def test_existing_cancel_and_procurement_gui_work_on_v3(self):
        identifier = self.pending_sale()
        window = self.open_history()
        self.select(window, identifier)
        window.cancel_button.invoke()
        self.assertTrue(self.store.get_stock_history(identifier).is_cancelled)
        self.assertIn("未確定 0件・0個", window.sales_summary_var.get())
        self.app.refresh_products(preferred_code="A")
        procurement = self.app.open_procurement()
        self.assertIsNotNone(procurement)
        procurement.name_var.set("雑貨")
        procurement.save_button.invoke()
        procurement.receipt_cases_var.set("0")
        procurement.receipt_units_var.set("1")
        procurement.receipt_total_var.set("100")
        procurement.receipt_button.invoke()
        self.assertIn("入荷を登録しました", procurement.status_var.get())
        procurement.tabs.select(procurement.history_frame)
        self.pump()
        receipt = self.store.list_stock_history(kind="receipt").items[0]
        procurement.history_tree.selection_set(str(receipt.id))
        self.pump()
        procurement.revision_total_var.set("200")
        procurement.revision_reason_var.set("伝票確認")
        procurement.revision_button.invoke()
        self.assertIn("訂正しました", procurement.history_status_var.get())

    def test_enter_ime_controls_and_compact_layout(self):
        self.app.deiconify()
        self.fill_shipment()
        self.pump()
        before = self.snapshot()
        with patch.object(self.store, "ship") as ship:
            for widget in (self.app.shipment_price_entry, self.app.shipment_kind_combo, self.app.ship_button):
                widget.focus_force()
                self.pump()
                for state in (0, 0x20000):
                    widget.event_generate("<Return>", state=state)
                    widget.event_generate("<KeyRelease-Return>", state=state)
                    self.pump()
            ship.assert_not_called()
        self.assertEqual(self.snapshot(), before)
        self.assertIn(self.app.master_price_entry, self.app.ime_input.entries)
        self.assertIn(self.app.shipment_price_entry, self.app.ime_input.entries)
        self.assertNotIn(self.app.shipment_reason_entry, self.app.ime_input.entries)
        self.assertLessEqual(self.app.winfo_reqheight(), 650)
        for control in (self.app.master_price_entry, self.app.shipment_kind_combo,
                        self.app.shipment_price_entry, self.app.ship_button):
            self.assertTrue(control.winfo_viewable())
            self.assertLessEqual(control.winfo_rootx() + control.winfo_width(),
                                 self.app.winfo_rootx() + self.app.winfo_width())
            self.assertLessEqual(control.winfo_rooty() + control.winfo_height(),
                                 self.app.winfo_rooty() + self.app.winfo_height())
        identifier = self.pending_sale()
        window = self.open_history()
        self.select(window, identifier)
        window.confirm_price_var.set("10")
        with patch.object(self.store, "confirm_sale_price") as confirm:
            for widget in (window.confirm_price_entry, window.confirm_price_button):
                widget.focus_force()
                self.pump()
                widget.event_generate("<Return>")
                self.pump()
            confirm.assert_not_called()
        self.assertIn(window.confirm_price_entry, self.app.ime_input.entries)


if __name__ == "__main__":
    unittest.main()
