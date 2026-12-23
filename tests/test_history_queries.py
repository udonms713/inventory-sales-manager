"""History query acceptance tests using explicitly named disposable databases."""

from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from functools import partial
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from history_view import HistoryPager
from inventory import HistoryReader, InventoryStore, MAX_INTEGER, SHIPMENT_KINDS, ValidationError
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class HistoryQueryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-history-query-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "history-query.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)

    def register(self, code="A", name="初版商品", case_size=6, reorder_point=5):
        return self.store.add_product(code, name, case_size, reorder_point)

    def rows(self, table):
        return [tuple(row) for row in self.store._connection.execute(
            f"SELECT * FROM {table} ORDER BY id"
        )]

    def latest_id(self, table):
        return self.store._connection.execute(
            f"SELECT id FROM {table} ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]

    def snapshot(self):
        connection = self.store._connection
        return (
            self.store.list_products(), self.rows("product_revisions"),
            self.rows("stock_movements"),
            [tuple(row) for row in connection.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
            )], connection.execute("PRAGMA user_version").fetchone()[0],
        )

    def receive_on(self, date, *, code="A", units=1):
        recorded_at = date + "T03:04:05.000000Z"
        with patch("schema.current_timestamps", return_value=(date, recorded_at)):
            self.store.receive(code, 0, units)
        return self.latest_id("stock_movements")

    def insert_receipts(self, count, code="A"):
        """Bulk real-SQL fixture, preserving the stock/ledger invariant."""
        connection = self.store._connection
        revision = connection.execute(
            "SELECT id, case_size FROM product_revisions WHERE product_code=? ORDER BY id DESC LIMIT 1",
            (code,),
        ).fetchone()
        with connection:
            connection.executemany(
                """INSERT INTO stock_movements
                   (product_code, product_revision_id, kind, quantity_delta,
                    business_date, recorded_at, receive_cases, receive_bottles,
                    case_size_at_receipt)
                   VALUES (?, ?, 'receipt', 1, '2026-10-29',
                           '2026-10-29T00:00:00Z', 0, 1, ?)""",
                [(code, revision["id"], revision["case_size"])] * count,
            )
            connection.execute("UPDATE products SET stock=stock+? WHERE code=?", (count, code))

    def test_product_history_lists_newest_first_and_finds_immediate_previous_product_version(self):
        self.register()
        first_id = self.latest_id("product_revisions")
        self.register("B", "別商品")
        self.store.update_product("A", "第二版商品", 12, 8)
        second_id = self.latest_id("product_revisions")
        self.store.update_product("B", "別商品の第二版", 24, 0)
        self.store.update_product("A", "第三版商品", 24, 9)
        third_id = self.latest_id("product_revisions")

        page = self.store.list_product_history("A")
        self.assertIsInstance(page.items, tuple)
        self.assertEqual([row.id for row in page.items], [third_id, second_id, first_id])
        self.assertEqual([row.operation for row in page.items], ["update", "update", "create"])
        self.assertIsNone(page.next_cursor)
        third, second, first = page.items
        self.assertIsNone(first.before)
        self.assertEqual((first.after.name, first.after.case_size, first.after.reorder_point),
                         ("初版商品", 6, 5))
        self.assertEqual(second.before, first.after)
        self.assertEqual(third.before, second.after)
        self.assertEqual((third.after.name, third.after.case_size, third.after.reorder_point),
                         ("第三版商品", 24, 9))
        self.assertEqual(self.store.get_product_history(second_id), second)

    def test_product_history_migration_has_no_previous_snapshot(self):
        connection = self.store._connection
        with connection:
            connection.execute("INSERT INTO products VALUES ('OLD', '移行商品', 12, 3, 0)")
            cursor = connection.execute(
                """INSERT INTO product_revisions
                   (product_code, operation, business_date, recorded_at, name, case_size, reorder_point)
                   VALUES ('OLD', 'migration', '2026-10-01', '2026-09-30T15:00:00Z',
                           '移行商品', 12, 3)"""
            )
            history_id = cursor.lastrowid
        history = self.store.get_product_history(history_id)
        self.assertEqual(history.operation, "migration")
        self.assertIsNone(history.before)
        self.assertEqual((history.after.name, history.after.case_size, history.after.reorder_point),
                         ("移行商品", 12, 3))
        self.assertEqual((history.business_date, history.recorded_at),
                         ("2026-10-01", "2026-09-30T15:00:00Z"))

    def test_product_history_page_boundary_keeps_previous_snapshot(self):
        self.register()
        for number in range(4):
            self.store.update_product("A", f"変更{number}", 6 + number, number)
        expected = self.store.list_product_history("A").items
        first = self.store.list_product_history("A", limit=2)
        self.assertEqual(first.next_cursor.before_id, first.items[-1].id)
        self.assertEqual(first.next_cursor.source, "product")
        second = self.store.list_product_history(cursor=first.next_cursor, limit=2)
        third = self.store.list_product_history(cursor=second.next_cursor, limit=2)
        self.assertEqual(first.items + second.items + third.items, expected)
        self.assertEqual(first.items[-1].before, second.items[0].after)
        self.assertEqual(second.items[-1].before, third.items[0].after)
        self.assertIsNone(third.next_cursor)

    def test_product_history_can_list_all_products_and_unknown_product_is_empty(self):
        self.register()
        self.register("B", "別商品")
        self.assertEqual([item.product_code for item in self.store.list_product_history().items],
                         ["B", "A"])
        self.assertEqual(self.store.list_product_history("MISSING").items, ())

    def test_stock_history_preserves_historical_names_and_receipt_breakdown(self):
        self.register()
        self.store.receive("A", 2, 3)
        receipt_id = self.latest_id("stock_movements")
        self.store.update_product("A", "変更後商品", 12, 8)
        self.store.ship("A", 4)
        shipment_id = self.latest_id("stock_movements")
        shipment, receipt = self.store.list_stock_history(product_code="A").items
        self.assertEqual((receipt.id, receipt.name, receipt.kind, receipt.quantity_delta),
                         (receipt_id, "初版商品", "receipt", 15))
        self.assertEqual((receipt.receive_cases, receipt.receive_bottles,
                          receipt.case_size_at_receipt), (2, 3, 6))
        self.assertEqual((shipment.id, shipment.name, shipment.kind, shipment.quantity_delta),
                         (shipment_id, "変更後商品", "shipment", -4))
        self.assertNotEqual(receipt.product_revision_id, shipment.product_revision_id)
        self.assertIsNone(shipment.receive_cases)
        self.assertIsNone(shipment.receive_bottles)
        self.assertIsNone(shipment.case_size_at_receipt)
        self.assertFalse(receipt.is_cancelled)
        self.assertIsNone(receipt.reversal_id)
        self.assertIsNone(receipt.reversal_of_id)
        self.assertIsNone(receipt.reason)

    def test_stock_detail_calculates_before_after_for_each_operation(self):
        self.register()
        self.store.receive("A", 1, 2)
        receipt_id = self.latest_id("stock_movements")
        self.register("B", "別商品")
        self.store.receive("B", 0, 100)
        self.store.ship("A", 3)
        shipment_id = self.latest_id("stock_movements")
        self.store.receive("A", 0, 2)
        last_id = self.latest_id("stock_movements")
        for history_id, before, after in ((receipt_id, 0, 8), (shipment_id, 8, 5),
                                         (last_id, 5, 7)):
            with self.subTest(history_id=history_id):
                detail = self.store.get_stock_history(history_id)
                self.assertEqual((detail.stock_before, detail.stock_after), (before, after))
                listed = next(item for item in self.store.list_stock_history().items
                              if item.id == history_id)
                for field in listed.__dataclass_fields__:
                    self.assertEqual(getattr(detail, field), getattr(listed, field))

    def test_stock_history_reversal_links_are_bidirectional_in_lists_and_details(self):
        self.register()
        self.store.receive("A", 1, 2)
        receipt_id = self.latest_id("stock_movements")
        original = self.store.get_stock_history(receipt_id)
        self.assertFalse(original.is_cancelled)
        self.assertIsNone(original.reversal_id)
        self.store.cancel_receipt(receipt_id)
        reversal_id = self.latest_id("stock_movements")
        reversal, receipt = self.store.list_stock_history(product_code="A").items
        self.assertEqual((receipt.reversal_id, reversal.reversal_of_id),
                         (reversal_id, receipt_id))
        self.assertTrue(receipt.is_cancelled)
        self.assertFalse(reversal.is_cancelled)
        self.assertIsNone(receipt.reversal_of_id)
        self.assertIsNone(reversal.reversal_id)
        self.assertEqual((reversal.kind, reversal.quantity_delta), ("reversal", -8))
        original_detail = self.store.get_stock_history(receipt_id)
        reversal_detail = self.store.get_stock_history(reversal_id)
        self.assertTrue(original_detail.is_cancelled)
        self.assertEqual(original_detail.reversal_id, reversal_detail.id)
        self.assertEqual(reversal_detail.reversal_of_id, original_detail.id)
        self.assertEqual((original_detail.stock_before, original_detail.stock_after), (0, 8))
        self.assertEqual((reversal_detail.stock_before, reversal_detail.stock_after), (8, 0))

    def test_adjustment_reason_and_balance_are_available_in_history(self):
        self.register()
        self.store.adjust_stock("A", 10, "INVENTORY_COUNT")
        self.store.adjust_stock("A", -2, "DAMAGE")
        page = self.store.list_stock_history(kind="adjustment")
        self.assertEqual([(item.kind, item.quantity_delta, item.reason) for item in page.items],
                         [("adjustment", -2, "DAMAGE"),
                          ("adjustment", 10, "INVENTORY_COUNT")])
        detail = self.store.get_stock_history(page.items[0].id)
        self.assertEqual((detail.reason, detail.stock_before, detail.stock_after), ("DAMAGE", 10, 8))
        self.assertIsNone(detail.reversal_id)
        self.assertIsNone(detail.reversal_of_id)
        self.assertFalse(detail.is_cancelled)

    def test_stock_detail_opening_balance_starts_at_zero(self):
        connection = self.store._connection
        with connection:
            connection.execute("INSERT INTO products VALUES ('OLD', '期首商品', 6, 5, 17)")
            revision_id = connection.execute(
                """INSERT INTO product_revisions
                   (product_code, operation, business_date, recorded_at, name, case_size, reorder_point)
                   VALUES ('OLD', 'migration', '2026-10-01', '2026-10-01T00:00:00Z',
                           '期首商品', 6, 5)"""
            ).lastrowid
            history_id = connection.execute(
                """INSERT INTO stock_movements
                   (product_code, product_revision_id, kind, quantity_delta, business_date, recorded_at)
                   VALUES ('OLD', ?, 'opening', 17, '2026-10-01', '2026-10-01T00:00:00Z')""",
                (revision_id,),
            ).lastrowid
        detail = self.store.get_stock_history(history_id)
        self.assertEqual((detail.kind, detail.stock_before, detail.stock_after), ("opening", 0, 17))

    def test_stock_history_filters_product_kind_and_inclusive_business_dates(self):
        self.register()
        self.register("B", "別商品")
        self.receive_on("2026-10-09")
        start_id = self.receive_on("2026-10-10")
        self.receive_on("2026-10-10", code="B")
        with patch("schema.current_timestamps", return_value=("2026-10-11", "2026-10-10T15:00:00Z")):
            self.store.ship("A", 1)
        end_id = self.receive_on("2026-10-12")
        self.receive_on("2026-10-13")
        page = self.store.list_stock_history(product_code="A", kind="receipt",
                                             date_start="2026-10-10", date_end="2026-10-12")
        self.assertEqual([row.id for row in page.items], [end_id, start_id])
        same_day = self.store.list_stock_history(date_start="2026-10-10", date_end="2026-10-10")
        self.assertEqual(len(same_day.items), 2)
        self.assertEqual({row.business_date for row in same_day.items}, {"2026-10-10"})
        self.assertEqual(self.store.list_stock_history(kind="opening").items, ())
        self.assertEqual(self.store.list_stock_history(product_code="MISSING").items, ())

    def test_stock_history_accepts_open_ended_date_ranges(self):
        self.register()
        first_id = self.receive_on("2026-10-10")
        second_id = self.receive_on("2026-10-11")
        third_id = self.receive_on("2026-10-12")
        self.assertEqual([item.id for item in self.store.list_stock_history(date_start="2026-10-11").items],
                         [third_id, second_id])
        self.assertEqual([item.id for item in self.store.list_stock_history(date_end="2026-10-11").items],
                         [second_id, first_id])

    def test_stock_cursor_keeps_all_filters_and_excludes_newer_insertions(self):
        self.register()
        self.register("B", "別商品")
        expected_ids = [self.receive_on("2026-10-10") for _ in range(5)][::-1]
        self.receive_on("2026-10-10", code="B")
        self.receive_on("2026-10-12")
        self.store.ship("A", 1)
        first = self.store.list_stock_history(product_code="A", kind="receipt",
                                              date_start="2026-10-10", date_end="2026-10-10", limit=2)
        self.assertEqual(first.next_cursor.source, "stock")
        self.assertEqual(first.next_cursor.before_id, first.items[-1].id)
        self.receive_on("2026-10-10")
        second = self.store.list_stock_history(cursor=first.next_cursor, limit=2)
        third = self.store.list_stock_history(cursor=second.next_cursor, limit=2)
        actual = first.items + second.items + third.items
        self.assertEqual([row.id for row in actual], expected_ids)
        self.assertEqual(len({row.id for row in actual}), 5)
        self.assertTrue(all(item.id < first.items[-1].id for item in second.items))
        self.assertTrue(all(item.id < second.items[-1].id for item in third.items))
        self.assertIsNone(third.next_cursor)

    def test_default_and_maximum_page_sizes(self):
        self.register()
        self.insert_receipts(205)
        self.assertEqual(len(self.store.list_stock_history().items), 50)
        first = self.store.list_stock_history(limit=200)
        self.assertEqual(len(first.items), 200)
        second = self.store.list_stock_history(cursor=first.next_cursor, limit=200)
        self.assertEqual(len(second.items), 5)
        self.assertIsNone(second.next_cursor)

    def test_product_history_default_and_maximum_page_sizes(self):
        self.register()
        connection = self.store._connection
        with connection:
            connection.executemany(
                """INSERT INTO product_revisions
                   (product_code, operation, business_date, recorded_at, name, case_size, reorder_point)
                   VALUES ('A', 'update', '2026-10-29', '2026-10-29T00:00:00Z', ?, 6, 5)""",
                [(f"商品{number}",) for number in range(204)],
            )
            connection.execute("UPDATE products SET name='商品203' WHERE code='A'")
        self.assertEqual(len(self.store.list_product_history().items), 50)
        first = self.store.list_product_history(limit=200)
        self.assertEqual(len(first.items), 200)
        last = self.store.list_product_history(cursor=first.next_cursor, limit=200)
        self.assertEqual(len(last.items), 5)
        self.assertIsNone(last.next_cursor)

    def test_limit_rejects_out_of_range_and_non_integer_values(self):
        for limit in (0, -1, 201, True, False, 1.5, "50", None):
            for listing in (self.store.list_stock_history, self.store.list_product_history):
                with self.subTest(limit=limit, listing=listing.__name__):
                    with self.assertRaises(ValidationError):
                        listing(limit=limit)

    def test_invalid_or_reversed_business_date_filters_are_rejected(self):
        invalid_dates = ("2026-1-01", "2026-01-1", "20261029", "2026-02-29", "2026-13-01",
                         "2026-04-31", "0000-01-01", "2026-10-29T00:00:00Z", "", 20261029)
        for value in invalid_dates:
            for field in ("date_start", "date_end"):
                with self.subTest(value=value, field=field):
                    with self.assertRaises(ValidationError):
                        self.store.list_stock_history(**{field: value})
        with self.assertRaises(ValidationError):
            self.store.list_stock_history(date_start="2026-10-30", date_end="2026-10-29")
        self.assertEqual(self.store.list_stock_history(date_start="2024-02-29").items, ())

    def test_unknown_history_kind_is_rejected(self):
        for kind in ("入荷", "sale", "receipt' OR 1=1 --", "", 1):
            with self.subTest(kind=kind):
                with self.assertRaises(ValidationError):
                    self.store.list_stock_history(kind=kind)

    def test_cursor_rejects_changed_conditions_or_another_history_source(self):
        self.register()
        self.store.update_product("A", "第二版", 12, 8)
        self.receive_on("2026-10-10")
        self.receive_on("2026-10-10")
        cursor = self.store.list_stock_history(product_code="A", kind="receipt",
                                               date_start="2026-10-10", date_end="2026-10-10",
                                               limit=1).next_cursor
        for changed in ({"product_code": "B"}, {"kind": "shipment"},
                        {"date_start": "2026-10-09"}, {"date_end": "2026-10-11"}):
            with self.subTest(changed=changed):
                with self.assertRaises(ValidationError):
                    self.store.list_stock_history(cursor=cursor, **changed)
        self.assertEqual(len(self.store.list_stock_history(
            cursor=cursor, product_code="A", kind="receipt", date_start="2026-10-10",
            date_end="2026-10-10", limit=1,
        ).items), 1)
        master_cursor = self.store.list_product_history("A", limit=1).next_cursor
        with self.assertRaises(ValidationError):
            self.store.list_product_history("B", cursor=master_cursor)
        with self.assertRaises(ValidationError):
            self.store.list_stock_history(cursor=master_cursor)
        with self.assertRaises(ValidationError):
            self.store.list_product_history(cursor=cursor)

    def test_cursor_accepts_same_product_filter_with_surrounding_whitespace(self):
        self.register()
        self.store.update_product("A", "第二版", 12, 2)
        self.store.receive("A", 0, 2)
        self.store.receive("A", 0, 1)
        product_page = self.store.list_product_history(" A ", limit=1)
        stock_page = self.store.list_stock_history(product_code=" A ", limit=1)
        for fetch, page in ((self.store.list_product_history, product_page),
                            (self.store.list_stock_history, stock_page)):
            with self.subTest(source=page.next_cursor.source):
                next_page = fetch(product_code=" A ", cursor=page.next_cursor, limit=1)
                self.assertEqual(len(next_page.items), 1)
                self.assertEqual(next_page.items[0].product_code, "A")
                self.assertLess(next_page.items[0].id, page.items[-1].id)

    def test_unknown_or_invalid_detail_ids_are_rejected(self):
        for history_id in (1, MAX_INTEGER, 0, -1, True, 1.5, "missing", MAX_INTEGER + 1):
            for detail in (self.store.get_product_history, self.store.get_stock_history):
                with self.subTest(history_id=history_id, detail=detail.__name__):
                    with self.assertRaises(ValidationError):
                        detail(history_id)

    def test_empty_history_pages_have_no_next_cursor(self):
        for page in (self.store.list_product_history(), self.store.list_stock_history()):
            self.assertEqual(page.items, ())
            self.assertIsNone(page.next_cursor)

    def test_history_queries_work_read_only_without_changing_data_schema_or_version(self):
        self.register()
        self.store.update_product("A", "第二版", 12, 8)
        self.store.receive("A", 1, 2)
        self.store.ship("A", 3)
        before = self.snapshot()
        before_bytes = self.database.read_bytes()
        connection = self.store._connection
        connection.execute("PRAGMA query_only = ON")
        product_page = self.store.list_product_history("A", limit=1)
        self.store.list_product_history(cursor=product_page.next_cursor)
        self.store.get_product_history(product_page.items[0].id)
        stock_page = self.store.list_stock_history(product_code="A", limit=1)
        self.store.list_stock_history(cursor=stock_page.next_cursor)
        self.store.get_stock_history(stock_page.items[0].id)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)
        self.assertEqual(before[-1], 1)

    def test_stock_list_omits_balances_and_does_not_query_stock_or_sql_aggregates(self):
        self.register()
        self.store.receive("A", 1, 0)
        self.store.ship("A", 2)

        def authorizer(action, first, second, _database, _trigger):
            if action == sqlite3.SQLITE_READ and first == "products" and second == "stock":
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_FUNCTION and (second or "").lower() in ("sum", "total"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.store._connection.set_authorizer(authorizer)
        try:
            page = self.store.list_stock_history()
        finally:
            self.store._connection.set_authorizer(None)
        self.assertEqual(len(page.items), 2)
        for movement in page.items:
            self.assertFalse(hasattr(movement, "stock_before"))
            self.assertFalse(hasattr(movement, "stock_after"))

    def test_all_history_queries_translate_real_lock_timeouts_to_busy(self):
        self.register()
        product_history_id = self.latest_id("product_revisions")
        self.store.receive("A", 1, 0)
        stock_history_id = self.latest_id("stock_movements")
        before = self.snapshot()
        self.store._connection.execute("PRAGMA busy_timeout = 40")
        writer = sqlite3.connect(self.database)
        self.addCleanup(writer.close)
        writer.execute("BEGIN EXCLUSIVE")
        try:
            for query in (
                lambda: self.store.list_product_history("A"),
                lambda: self.store.get_product_history(product_history_id),
                lambda: self.store.list_stock_history(product_code="A"),
                lambda: self.store.get_stock_history(stock_history_id),
            ):
                with self.subTest(query=query):
                    with self.assertRaises(schema.DatabaseBusyError) as raised:
                        query()
                    self.assertEqual(str(raised.exception), schema.DB_BUSY_MESSAGE)
                    self.assertNotIn("database is locked", str(raised.exception))
        finally:
            writer.rollback()
        self.assertEqual(self.snapshot(), before)

    def test_detail_balance_handles_large_cumulative_turnover_without_integer_overflow(self):
        self.register()
        for _ in range(2):
            self.receive_on("2026-10-01", units=MAX_INTEGER)
            with patch("schema.current_timestamps", return_value=("2026-10-02", "2026-10-02T00:00:00Z")):
                self.store.ship("A", MAX_INTEGER)
        last_id = self.receive_on("2026-10-01", units=10)
        detail = self.store.get_stock_history(last_id)
        self.assertEqual((detail.stock_before, detail.stock_after), (0, 10))
        self.assertEqual(self.store.get_product("A").stock, 10)

    def test_result_objects_and_cursor_are_immutable(self):
        self.register()
        self.store.update_product("A", "第二版", 12, 8)
        self.insert_receipts(2)
        page = self.store.list_product_history("A", limit=1)
        movement_page = self.store.list_stock_history(limit=1)
        detail = self.store.get_stock_history(movement_page.items[0].id)
        for value, field, replacement in (
            (page, "items", ()), (page.next_cursor, "before_id", 0),
            (page.items[0], "operation", "create"),
            (page.items[0].after, "name", "改変"),
            (movement_page.items[0], "quantity_delta", 999),
            (detail, "stock_after", 999),
        ):
            with self.subTest(type=type(value).__name__):
                with self.assertRaises(FrozenInstanceError):
                    setattr(value, field, replacement)


class ShipmentHistoryQueryTests(unittest.TestCase):
    """使い捨てSQLiteで出荷区分の取得条件とページ境界を確認する。"""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-shipment-query-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "shipment-query.sqlite3"
        schema.create_v3_database(self.database)
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        for code in ("A", "B"):
            self.store.add_product(code, "商品" + code, 6, 0)
            self.store.receive(code, bottles=1000)

    def ship(self, kind, *, code="A", day="2026-11-01", price=None):
        with patch("schema.current_timestamps", return_value=(day, day + "T01:00:00Z")):
            if kind is not None:
                self.store.ship(code, 2, shipment_kind=kind, sale_unit_price_yen=price)
            else:
                # 移行済みの旧出荷と同じく、付帯情報を持たない元履歴を用意する。
                with self.store._connection as connection:
                    connection.execute("""INSERT INTO stock_movements
                        (product_code, product_revision_id, kind, quantity_delta,
                         business_date, recorded_at, sale_unit_price_yen)
                        SELECT product_code, id, 'shipment', -2, ?, ?, 999
                        FROM product_revisions WHERE product_code = ? ORDER BY id DESC LIMIT 1
                        """, (day, day + "T01:00:00Z", code))
                    connection.execute("UPDATE products SET stock = stock - 2 WHERE code = ?", (code,))
        return self.store._connection.execute("SELECT MAX(id) FROM stock_movements").fetchone()[0]

    def test_all_categories_keep_cancelled_originals_and_latest_prices(self):
        expected = {}
        for kind in (*SHIPMENT_KINDS, None):
            live = self.ship(kind)
            cancelled = self.ship(kind)
            if kind == "SALE":
                for revision, price in ((0, 150), (1, 180)):
                    self.store.confirm_sale_price(live, expected_revision_no=revision, sale_unit_price_yen=price)
                self.store.confirm_sale_price(cancelled, expected_revision_no=0, sale_unit_price_yen=95)
            self.store.cancel_shipment(cancelled)
            expected[kind or "UNKNOWN"] = [cancelled, live]
        with closing(HistoryReader(self.database)) as reader:
            for kind in (None, *expected):
                with self.subTest(kind=kind):
                    page = reader.list_stock_history(kind="shipment", shipment_kind=kind)
                    ids = sorted(sum(expected.values(), []), reverse=True) if kind is None else expected[kind]
                    self.assertEqual([item.id for item in page.items], ids)
                    self.assertIsNone(page.next_cursor)
                    self.assertEqual(page, self.store.list_stock_history(kind="shipment", shipment_kind=kind))
                    for item in page.items:
                        self.assertEqual(item.quantity_delta, -2)
                        self.assertEqual(item.is_cancelled, item.id in [pair[0] for pair in expected.values()])
                        detail = reader.get_stock_history(item.id)
                        self.assertEqual((item.shipment_kind, item.sale_unit_price_yen, item.reversal_id),
                                         (detail.shipment_kind, detail.sale_unit_price_yen, detail.reversal_id))
                        if item.shipment_kind == "SALE":
                            self.assertEqual(item.sale_unit_price_yen, 95 if item.is_cancelled else 180)
                            self.assertEqual(item.shipment_revision_no, 1 if item.is_cancelled else 2)
                        else:
                            self.assertIsNone(item.sale_unit_price_yen)

    def test_product_date_pending_and_category_are_all_and_conditions(self):
        records = []
        for code in ("A", "B"):
            for day in ("2026-11-01", "2026-11-02", "2026-11-03"):
                for kind in (*SHIPMENT_KINDS, None):
                    identifier = self.ship(kind, code=code, day=day)
                    records.append((identifier, code, day, kind, True))
        confirmed = self.ship("SALE", price=200)
        cancelled = self.ship("SALE")
        self.store.cancel_shipment(cancelled)
        records.extend(((confirmed, "A", "2026-11-01", "SALE", False),
                        (cancelled, "A", "2026-11-01", "SALE", False)))
        with closing(HistoryReader(self.database)) as reader:
            for kind in (None, *SHIPMENT_KINDS, "UNKNOWN"):
                for code in (None, "A", "B", "MISSING"):
                    for pending in (False, True):
                        with self.subTest(kind=kind, code=code, pending=pending):
                            page = reader.list_stock_history(
                                kind="shipment", shipment_kind=kind, product_code=code,
                                date_start="2026-11-01", date_end="2026-11-02", pending_sales_only=pending)
                            expected = [identifier for identifier, product, day, category, is_pending in records
                                        if (code is None or product == code) and "2026-11-01" <= day <= "2026-11-02"
                                        and (kind is None or (category or "UNKNOWN") == kind)
                                        and (not pending or category == "SALE" and is_pending)]
                            self.assertEqual([item.id for item in page.items], sorted(expected, reverse=True))
                            self.assertIsNone(page.next_cursor)

    def test_category_is_applied_in_sql_before_fifty_row_pagination(self):
        expected = []
        for index in range(101):
            day = "2026-11-01" if index < 50 else "2026-11-02"
            expected.append(self.ship("VENDING_RESTOCK", day=day))
            self.ship("OTHER", day=day)
        expected.reverse()
        with closing(HistoryReader(self.database)) as reader:
            pager = HistoryPager(partial(reader.list_stock_history, exclude_reversals=True))
            filters = dict(kind="shipment", shipment_kind="VENDING_RESTOCK", product_code="A",
                           date_start="2026-11-01", date_end="2026-11-02", pending_sales_only=False)
            statements = []
            reader._connection.set_trace_callback(statements.append)
            pager.search(**filters)
            for number, ids in enumerate((expected[:50], expected[50:100], expected[100:]), 1):
                self.assertEqual(pager.page_number, number)
                self.assertEqual([item.id for item in pager.items], ids)
                self.assertEqual(pager.has_next, number < 3)
                self.assertEqual(pager.filters, filters)
                if pager.has_next:
                    self.assertEqual(pager._next_cursor.shipment_kind, "VENDING_RESTOCK")
                    pager.next()
            self.assertEqual(len(statements), 3)
            for sql in statements:
                self.assertIn("s.shipment_kind = 'VENDING_RESTOCK'", sql)
                self.assertIn("LIMIT 51", sql)
            self.assertIn(f"m.id < {expected[49]}", statements[1])
            self.assertIn(f"m.id < {expected[99]}", statements[2])
            reader._connection.set_trace_callback(None)
            self.assertEqual([item.id for item in pager.previous()], expected[50:100])
            self.assertEqual([item.id for item in pager.previous()], expected[:50])
            for start, end, ids, sizes in (
                    ("2026-11-01", "2026-11-01", expected[51:], [50]),
                    ("2026-11-02", "2026-11-02", expected[:51], [50, 1]),
                    ("2026-11-01", "2026-11-02", expected, [50, 50, 1]),
                    ("2026-11-03", "2026-11-03", [], [0])):
                pager.search(**dict(filters, date_start=start, date_end=end))
                actual, lengths = list(pager.items), [len(pager.items)]
                while pager.has_next:
                    actual.extend(pager.next())
                    lengths.append(len(pager.items))
                self.assertEqual([item.id for item in actual], ids)
                self.assertEqual(lengths, sizes)
            pager.search(**filters)
            pager.next()
            pager.search(**dict(filters, shipment_kind="OTHER"))
            self.assertEqual(pager.page_number, 1)
            self.assertFalse(pager.has_previous)
            self.assertEqual(len(pager.items), 50)
            self.assertTrue(all(item.shipment_kind == "OTHER" for item in pager.items))

    def test_cursor_inherits_category_and_rejects_changes_before_sql(self):
        first = self.ship("SALE")
        second = self.ship("SALE")
        self.ship("OTHER")
        page = self.store.list_stock_history(kind="shipment", shipment_kind="SALE", limit=1)
        self.assertEqual([item.id for item in page.items], [second])
        self.assertEqual(page.next_cursor.shipment_kind, "SALE")
        self.assertEqual([item.id for item in self.store.list_stock_history(
            cursor=page.next_cursor).items], [first])
        statements = []
        self.store._connection.set_trace_callback(statements.append)
        try:
            for invalid in ("OTHER", "UNKNOWN"):
                with self.assertRaises(ValidationError):
                    self.store.list_stock_history(cursor=page.next_cursor, shipment_kind=invalid)
            for invalid in ("bad", "", True, [], {}, "SALE' OR 1=1 --"):
                with self.subTest(invalid=invalid):
                    with self.assertRaises(ValidationError):
                        self.store.list_stock_history(kind="shipment", shipment_kind=invalid)
                    with self.assertRaises(ValidationError):
                        self.store.list_stock_history(cursor=replace(page.next_cursor, shipment_kind=invalid))
        finally:
            self.store._connection.set_trace_callback(None)
        self.assertEqual(statements, [])

    def test_non_shipment_kinds_ignore_category_without_dropping_other_conditions(self):
        target = self.ship("SALE")
        self.store.cancel_shipment(target)
        self.store.adjust_stock("A", 1, "INVENTORY_COUNT")
        for kind in (None, "opening", "receipt", "adjustment", "reversal"):
            for pending in (False, True):
                filters = dict(kind=kind, product_code="A", pending_sales_only=pending)
                expected = self.store.list_stock_history(**filters)
                for category in (*SHIPMENT_KINDS, "UNKNOWN"):
                    self.assertEqual(self.store.list_stock_history(**filters, shipment_kind=category), expected)

    def test_v1_v2_classify_shipments_as_unknown_without_querying_v3_tables(self):
        for version in (1, 2):
            database = self.directory / f"old-v{version}.sqlite3"
            if version == 2:
                schema.create_v2_database(database)
            with closing(InventoryStore(database)) as store:
                store.add_product("A", "旧商品", 6, 0)
                store.receive("A", bottles=200)
                for _ in range(51):
                    store.ship("A", 1)
                ids = [row[0] for row in store._connection.execute(
                    "SELECT id FROM stock_movements WHERE kind = 'shipment' ORDER BY id DESC")]
                store.cancel_shipment(ids[0])
                before = database.read_bytes()
                with closing(HistoryReader(database)) as reader:
                    statements = []
                    reader._connection.set_trace_callback(statements.append)
                    for loader in (store.list_stock_history, reader.list_stock_history):
                        first = loader(kind="shipment", shipment_kind="UNKNOWN")
                        second = loader(cursor=first.next_cursor)
                        self.assertEqual([item.id for item in first.items + second.items], ids)
                        self.assertEqual((len(first.items), len(second.items)), (50, 1))
                        self.assertTrue(first.items[0].is_cancelled)
                        self.assertIsNone(second.next_cursor)
                        self.assertEqual(loader(kind="shipment", shipment_kind="UNKNOWN",
                                                pending_sales_only=True).items, ())
                        for category in SHIPMENT_KINDS:
                            self.assertEqual(loader(kind="shipment", shipment_kind=category).items, ())
                    self.assertNotIn("shipment_revisions", " ".join(statements))
                self.assertEqual(schema.validate_schema(store._connection), version)
                self.assertEqual(database.read_bytes(), before)

    def test_category_searches_preserve_all_data_schema_version_and_database_bytes(self):
        for kind in (*SHIPMENT_KINDS, None):
            self.ship(kind)
        before = (self.database.read_bytes(), tuple(self.store._connection.iterdump()),
                  schema._version(self.store._connection), self.store._connection.total_changes)
        with closing(HistoryReader(self.database)) as reader:
            for kind in (None, *SHIPMENT_KINDS, "UNKNOWN"):
                for loader in (reader.list_stock_history, self.store.list_stock_history):
                    first = loader(kind="shipment", shipment_kind=kind, limit=1)
                    cursor = first.next_cursor
                    while cursor is not None:
                        cursor = loader(cursor=cursor, limit=1).next_cursor
            self.assertEqual(reader._connection.total_changes, 0)
        self.assertEqual((self.database.read_bytes(), tuple(self.store._connection.iterdump()),
                          schema._version(self.store._connection), self.store._connection.total_changes), before)


if __name__ == "__main__":
    unittest.main()
