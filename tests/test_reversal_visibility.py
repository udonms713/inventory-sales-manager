"""GUI visibility policy against new disposable databases; internal ledger stays intact."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import backup
import restore_backup
from app import InventoryApp
from history_view import HistoryPager
from inventory import CancellationError, HistoryCursor, InventoryStore, ValidationError


WORKSPACE = Path(__file__).resolve().parents[1]


class ReversalVisibilityQueryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-reversal-query-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "new.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("P", "検証商品", 6, 0)

    def latest(self):
        return self.store.list_stock_history(limit=1).items[0]

    def test_both_reversals_keep_originals_all_normal_kinds_and_balances(self):
        with self.store._history_write():
            self.store._record_movement(self.store.get_product("P"), "opening", 0)
        self.store.receive("P", 0, 10)
        receipt = self.latest()
        self.store.ship("P", 3)
        shipment = self.latest()
        self.assertEqual(self.store.get_product("P").stock, 7)
        self.store.cancel_shipment(shipment.id)
        self.assertEqual(self.store.get_product("P").stock, 10)
        shipment_reversal = self.latest()
        self.store.cancel_receipt(receipt.id)
        self.assertEqual(self.store.get_product("P").stock, 0)
        receipt_reversal = self.latest()
        self.store.adjust_stock("P", 2, "OTHER")
        adjustment = self.latest()
        self.store.receive("P", 0, 2)
        self.store.ship("P", 1)
        before = self.database.read_bytes()
        details = {item.id: self.store.get_stock_history(item.id)
                   for item in self.store.list_stock_history().items}
        reader = self.store.open_history_reader()
        self.addCleanup(reader.close)
        visible = reader.list_stock_history(exclude_reversals=True).items
        self.assertEqual({item.kind for item in visible},
                         {"opening", "receipt", "shipment", "adjustment"})
        self.assertEqual(len(visible), 6)
        self.assertEqual(reader.list_stock_history(), self.store.list_stock_history())
        self.assertEqual(len(reader.list_stock_history().items), 8)
        self.assertEqual(len(reader.list_stock_history(kind="reversal").items), 2)
        originals = {item.id: item for item in visible}
        for original, reversal, balances in (
                (receipt, receipt_reversal, (10, 0)),
                (shipment, shipment_reversal, (7, 10))):
            self.assertTrue(originals[original.id].is_cancelled)
            self.assertEqual(originals[original.id].reversal_id, reversal.id)
            self.assertNotIn(reversal.id, originals)
            detail = reader.get_stock_history(reversal.id)
            self.assertEqual((detail.stock_before, detail.stock_after), balances)
            self.assertEqual(detail.reversal_of_id, original.id)
            self.assertEqual(detail.reversal_of_kind, original.kind)
            self.assertEqual(self.store.check_cancellation(original.id).reason_code,
                             "ALREADY_CANCELLED")
            self.assertEqual(self.store.check_cancellation(reversal.id).reason_code, "REVERSAL")
            cancel = (self.store.cancel_receipt if original.kind == "receipt"
                      else self.store.cancel_shipment)
            with self.assertRaises(CancellationError):
                cancel(original.id)
        detail = reader.get_stock_history(adjustment.id)
        self.assertEqual((detail.stock_before, detail.stock_after), (0, 2))
        self.assertEqual(self.store.get_product("P").stock, 3)
        self.assertEqual(sum(item.quantity_delta for item in reader.list_stock_history().items), 3)
        self.assertEqual(details, {key: reader.get_stock_history(key) for key in details})
        self.assertEqual(self.store._connection.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(self.database.read_bytes(), before)

    def test_visible_page_boundaries_with_many_leading_middle_and_trailing_reversals(self):
        for count in (0, 1, 49, 50, 51, 100, 101):
            with self.subTest(visible=count):
                code = f"P{count}"
                self.store.add_product(code, "境界確認", 6, 0)
                # Originals are outside the searched date. Their reversals surround
                # and interrupt the visible rows, including the 50-row boundary.
                with patch("schema.current_timestamps", return_value=(
                        "2026-10-01", "2026-10-01T00:00:00Z")):
                    originals = []
                    for _ in range(130):
                        self.store.receive(code, 0, 1)
                        originals.append(self.latest().id)
                expected = []
                with patch("schema.current_timestamps", return_value=(
                        "2026-10-02", "2026-10-02T00:00:00Z")):
                    for key in originals[:55]:
                        self.store.cancel_receipt(key)
                    for index in range(count):
                        self.store.receive(code, 0, 1)
                        expected.append(self.latest().id)
                        if index == 49:
                            for key in originals[55:75]:
                                self.store.cancel_receipt(key)
                    for key in originals[75:]:
                        self.store.cancel_receipt(key)
                filters = dict(product_code=code, date_start="2026-10-02",
                               date_end="2026-10-02", exclude_reversals=True)
                pager = HistoryPager(self.store.list_stock_history)
                pager.search(**filters)
                seen, pages = [], []
                while True:
                    pages.append(pager.items)
                    self.assertEqual(len(pager.items), min(50, count - len(seen)))
                    self.assertTrue(all(item.kind != "reversal" for item in pager.items))
                    seen.extend(item.id for item in pager.items)
                    self.assertEqual(pager.has_next, len(seen) < count)
                    if not pager.has_next:
                        break
                    self.assertTrue(pager._next_cursor.exclude_reversals)
                    self.assertEqual(pager._next_cursor.before_id, pager.items[-1].id)
                    pager.next()
                self.assertEqual(seen, list(reversed(expected)))
                self.assertEqual(len(set(seen)), count)
                for previous in reversed(pages[:-1]):
                    self.assertEqual(pager.previous(), previous)
                self.assertFalse(pager.has_previous)
                self.assertEqual(pager.refresh(), pages[0])
                # Even a reversal-only search has no empty follow-up page.
                empty = self.store.list_stock_history(**filters, kind="reversal")
                self.assertEqual(empty.items, ())
                self.assertIsNone(empty.next_cursor)

    def test_cursor_inherits_policy_and_rejects_switching_in_either_direction(self):
        for _ in range(4):
            self.store.receive("P", 0, 1)
            self.store.cancel_receipt(self.latest().id)
        for exclude in (False, True):
            with self.subTest(exclude=exclude):
                page = self.store.list_stock_history(exclude_reversals=exclude, limit=2)
                self.assertIs(page.next_cursor.exclude_reversals, exclude)
                second = self.store.list_stock_history(cursor=page.next_cursor, limit=2)
                explicit = self.store.list_stock_history(cursor=page.next_cursor, limit=2,
                                                        exclude_reversals=exclude)
                self.assertEqual(second, explicit)
                self.assertTrue(all((item.kind != "reversal") or not exclude
                                    for item in second.items))
                with self.assertRaises(ValidationError):
                    self.store.list_stock_history(cursor=page.next_cursor,
                                                  exclude_reversals=not exclude)

    def test_invalid_policy_and_product_cursor_are_rejected(self):
        for value in (0, 1, "true", [], {}):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    self.store.list_stock_history(exclude_reversals=value)
                with self.assertRaises(ValidationError):
                    self.store.list_stock_history(cursor=HistoryCursor(
                        "stock", None, exclude_reversals=value))
        with self.assertRaises(ValidationError):
            self.store.list_product_history(cursor=HistoryCursor(
                "product", None, exclude_reversals=True))
        self.assertFalse(HistoryCursor("stock", None).exclude_reversals)

    def test_search_filters_apply_together_and_dates_are_inclusive(self):
        expected = {}
        for day in ("2026-10-01", "2026-10-02", "2026-10-03"):
            with patch("schema.current_timestamps", return_value=(day, day + "T00:00:00Z")):
                self.store.receive("P", 0, 3)
                receipt = self.latest()
                self.store.ship("P", 1)
                shipment = self.latest()
                self.store.cancel_shipment(shipment.id)
                self.store.cancel_receipt(receipt.id)
                self.store.adjust_stock("P", 1, "OTHER")
                expected[day] = [self.latest().id, shipment.id, receipt.id]
        self.store.add_product("OTHER", "別商品", 6, 0)
        self.store.receive("OTHER", 0, 1)
        filters = dict(product_code="P", date_start="2026-10-02", date_end="2026-10-02",
                       exclude_reversals=True)
        page = self.store.list_stock_history(**filters)
        self.assertEqual([item.id for item in page.items], expected["2026-10-02"])
        for kind in ("receipt", "shipment", "adjustment"):
            rows = self.store.list_stock_history(**filters, kind=kind).items
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].kind, kind)
        self.assertEqual(self.store.list_stock_history(**filters, kind="reversal").items, ())
        self.assertEqual(self.store.list_stock_history(
            **dict(filters, product_code="MISSING")).items, ())
        page = self.store.list_stock_history(**dict(filters, date_end="2026-10-03"))
        self.assertEqual([item.id for item in page.items],
                         expected["2026-10-03"] + expected["2026-10-02"])

    def test_backup_and_restore_keep_reversals_details_and_visibility_policy(self):
        self.store.receive("P", 0, 5)
        receipt = self.latest()
        self.store.ship("P", 2)
        self.store.cancel_shipment(self.latest().id)
        self.store.cancel_receipt(receipt.id)
        expected = self.store.list_stock_history()
        details = {item.id: self.store.get_stock_history(item.id) for item in expected.items}
        manager = backup.BackupManager(self.database, self.directory / "new-backups",
                                       state_root=self.directory / "new-state")
        result = manager.run(manual=True)
        self.assertTrue(result.success, result.message)
        target = self.directory / "new-restored.sqlite3"
        restore_backup.restore_database(result.path, target)
        restored = InventoryStore(target)
        self.addCleanup(restored.close)
        self.assertEqual(restored.list_stock_history(), expected)
        self.assertEqual({key: restored.get_stock_history(key) for key in details}, details)
        self.assertEqual(len(restored.list_stock_history(kind="reversal").items), 2)
        self.assertEqual(len(restored.list_stock_history(exclude_reversals=True).items), 2)
        self.assertEqual(restored.get_product("P").stock, 0)


class ReversalVisibilityGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-reversal-gui-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.store = InventoryStore(Path(directory.name) / "new.sqlite3")
        self.addCleanup(self.store.close)
        self.store.add_product("P", "検証商品", 6, 0)
        self.store.receive("P", 0, 10)
        self.receipt = self.store.list_stock_history().items[0]
        self.store.cancel_receipt(self.receipt.id)
        self.reversal = self.store.list_stock_history().items[0]
        self.app = InventoryApp(self.store)
        self.addCleanup(self.app.destroy)
        self.app.withdraw()

    def test_gui_hides_reversal_and_keeps_cancelled_original(self):
        self.assertEqual(self.reversal.kind, "reversal")
        self.assertEqual(self.reversal.reversal_of_id, self.receipt.id)
        self.assertTrue(self.store.get_stock_history(self.receipt.id).is_cancelled)
        window = self.app.open_history("stock")
        self.assertTrue(window.tree.exists(str(self.receipt.id)))
        self.assertFalse(window.tree.exists(str(self.reversal.id)))
        self.assertEqual(window.tree.item(str(self.receipt.id), "tags"), ("cancelled_original",))
        self.assertEqual(str(window.tree.tag_configure("cancelled_original", "foreground")), "#9b2525")
        self.assertTrue(window.cancelled_font.actual("overstrike"))
        self.assertIn("表示 1件", window.page_var.get())

    def assert_visible(self, window, count):
        self.app.update_idletasks()
        self.app.update()
        self.assertEqual(len(window.tree.get_children()), count)
        self.assertEqual(len(window.pager.items), count)
        self.assertIn(f"表示 {count}件", window.page_var.get())
        self.assertTrue(all(item.kind != "reversal" for item in window.pager.items))

    def test_search_kind_dates_and_refresh_preserve_gui_policy(self):
        with patch("schema.current_timestamps", return_value=(
                "2026-10-02", "2026-10-02T00:00:00Z")):
            self.store.receive("P", 0, 10)
            receipt = self.store.list_stock_history().items[0]
            self.store.ship("P", 2)
            shipment = self.store.list_stock_history().items[0]
            self.store.cancel_shipment(shipment.id)
            self.store.cancel_receipt(receipt.id)
            self.store.adjust_stock("P", 1, "OTHER")
        window = self.app.open_history("stock")
        window.code_var.set("P")
        window.date_start_var.set("2026-10-02")
        window.date_end_var.set("2026-10-02")
        for label, count in (("すべて", 3), ("入荷", 1), ("出荷", 1),
                             ("在庫調整", 1), ("入荷取消・出荷取消", 0)):
            with self.subTest(label=label):
                displayed = window.tree.get_children()
                items = window.pager.items
                applied = window.pager.filters
                page = window.pager.page_number
                with patch.object(window.pager, "_loader", wraps=window.pager._loader) as load:
                    window.kind_var.set(label)
                    self.assert_visible(window, len(displayed))
                    self.assertEqual(window.tree.get_children(), displayed)
                    self.assertEqual(window.pager.items, items)
                    self.assertEqual(window.pager.filters, applied)
                    self.assertEqual(window.pager.page_number, page)
                    load.assert_not_called()
                self.assertTrue(window.search())
                self.assert_visible(window, count)
                window.refresh_button.invoke()
                self.assert_visible(window, count)
                self.assertFalse(window.pager.has_next)
                self.assertFalse(window.pager.has_previous)
        window.code_var.set("MISSING")
        window.search()
        self.assert_visible(window, 0)
        self.assertEqual(len(self.store.list_stock_history(kind="reversal").items), 3)

    def test_gui_paging_search_update_counts_and_scroll_position(self):
        self.store.add_product("Q", "ページ確認", 6, 0)
        expected = []
        for index in range(101):
            self.store.receive("Q", 0, 1)
            key = self.store.list_stock_history(limit=1).items[0].id
            expected.append(key)
            if index < 75:
                self.store.cancel_receipt(key)
        window = self.app.open_history("stock")
        window.code_var.set("Q")
        window.search()
        pages = []
        for count in (50, 50, 1):
            self.assert_visible(window, count)
            pages.append(window.tree.get_children())
            if window.pager.has_next:
                window.tree.yview_moveto(0.5)
                window.next_button.invoke()
                self.app.update()
                self.assertEqual(window.tree.yview()[0], 0)
        seen = [int(key) for page in pages for key in page]
        self.assertEqual(seen, list(reversed(expected)))
        self.assertFalse(window.pager.has_next)
        window.previous_button.invoke()
        self.assert_visible(window, 50)
        self.assertEqual(window.tree.get_children(), pages[1])
        window.previous_button.invoke()
        self.assertEqual(window.tree.get_children(), pages[0])
        window.next_page()
        window.refresh_button.invoke()
        self.assertEqual(window.tree.get_children(), pages[0])
        window.next_page()
        window.search_button.invoke()
        self.assertEqual(window.tree.get_children(), pages[0])
        window.next_page()
        window.reload_after_stock_change()
        self.assertEqual(window.tree.get_children(), pages[0])
        self.assertFalse(window.pager.has_previous)

    def test_shipment_cancel_redraw_hides_reverse_keeps_original_and_detail(self):
        self.store.receive("P", 0, 10)
        self.store.ship("P", 3)
        shipment = self.store.list_stock_history().items[0]
        window = self.app.open_history("stock")
        window.tree.selection_set(str(shipment.id))
        self.app.update()
        with patch("history_gui.messagebox.askyesno", return_value=True), \
                patch("history_gui.messagebox.showinfo"):
            window.cancel_button.invoke()
        self.assertEqual(self.store.get_product("P").stock, 10)
        reverse = self.store.list_stock_history().items[0]
        self.assertEqual(reverse.kind, "reversal")
        self.assertFalse(window.tree.exists(str(reverse.id)))
        self.assertEqual(window.tree.item(str(shipment.id), "tags"), ("cancelled_original",))
        self.assert_visible(window, 3)
        window.tree.selection_set(str(shipment.id))
        self.app.update()
        self.assertTrue(window.cancel_button.instate(["disabled"]))
        window.open_detail()
        fields = dict(window.detail_window.fields)
        self.assertEqual(fields["取消履歴ID"], str(reverse.id))
        self.assertEqual(fields["操作前の在庫数"], "10")
        self.assertEqual(fields["操作後の在庫数"], "7")


if __name__ == "__main__":
    unittest.main()
