"""Cursor boundary regressions against explicitly named disposable databases."""

from pathlib import Path
import re
import tempfile
import unittest

from inventory import HistoryCursor, InventoryStore, MAX_INTEGER, ValidationError


WORKSPACE = Path(__file__).resolve().parents[1]


class IntegerSubclass(int):
    pass


class HistoryCursorRegressionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-history-cursor-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "history-cursor-regressions.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.revisions = []
        self.movements = []
        self.latest_revision = {}
        connection = self.store._connection
        with connection:
            for code in ("A", "B"):
                connection.execute(
                    "INSERT INTO products(code, name, case_size, reorder_point) VALUES (?, ?, 6, 0)",
                    (code, "商品" + code),
                )
                self.append_revision(code, "初版" + code, operation="create")
            # Each filtered history has more than one 50-row page. Other products,
            # kinds and dates provide gaps in the expected IDs.
            for number in range(67):
                self.append_revision("A", f"商品A-{number}")
                self.append_revision("B", f"商品B-{number}")
                self.append_movement("A")
                self.append_movement("B")
                self.append_movement("A", kind="adjustment", business_date="2026-10-11")
                if number % 7 == 0:
                    self.append_movement("A", business_date="2026-10-09")
                elif number % 7 == 1:
                    self.append_movement("A", business_date="2026-10-12")

    def append_revision(self, code, name, operation="update"):
        connection = self.store._connection
        cursor = connection.execute(
            """INSERT INTO product_revisions
               (product_code, operation, business_date, recorded_at, name, case_size, reorder_point)
               VALUES (?, ?, '2026-10-10', '2026-10-10T00:00:00Z', ?, 6, 0)""",
            (code, operation, name),
        )
        connection.execute("UPDATE products SET name = ? WHERE code = ?", (name, code))
        self.latest_revision[code] = cursor.lastrowid
        self.revisions.append((cursor.lastrowid, code))

    def append_movement(self, code, kind="receipt", business_date="2026-10-10"):
        connection = self.store._connection
        receipt_fields = (0, 1, 6) if kind == "receipt" else (None, None, None)
        cursor = connection.execute(
            """INSERT INTO stock_movements
               (product_code, product_revision_id, kind, quantity_delta,
                business_date, recorded_at, receive_cases, receive_bottles,
                case_size_at_receipt, reason)
               VALUES (?, ?, ?, 1, ?, '2026-10-10T00:00:00Z', ?, ?, ?, ?)""",
            (code, self.latest_revision[code], kind, business_date, *receipt_fields,
             "OTHER" if kind == "adjustment" else None),
        )
        connection.execute("UPDATE products SET stock = stock + 1 WHERE code = ?", (code,))
        self.movements.append((cursor.lastrowid, code, kind, business_date))

    def listing(self, source):
        return (self.store.list_product_history if source == "product"
                else self.store.list_stock_history)

    @staticmethod
    def filters(source):
        if source == "product":
            return {"product_code": "A"}
        return {"product_code": "A", "kind": "receipt",
                "date_start": "2026-10-10", "date_end": "2026-10-10"}

    def expected_ids(self, source, filtered=False):
        # The oracle uses IDs returned by fixture INSERTs, not either list API.
        if source == "product":
            ids = [row[0] for row in self.revisions if not filtered or row[1] == "A"]
        else:
            ids = [row[0] for row in self.movements
                   if not filtered or row[1:] == ("A", "receipt", "2026-10-10")]
        return sorted(ids, reverse=True)

    def collect_pages(self, source, limit, *, filtered=False, first_page=None):
        page = first_page
        if page is None:
            page = self.listing(source)(limit=limit, **(self.filters(source) if filtered else {}))
        collected = []
        for _ in range(1000):
            ids = [item.id for item in page.items]
            self.assertLessEqual(len(ids), limit)
            self.assertEqual(ids, sorted(ids, reverse=True))
            if collected and ids:
                self.assertLess(ids[0], collected[-1])
            collected.extend(ids)
            if page.next_cursor is None:
                self.assertEqual(len(collected), len(set(collected)))
                return collected
            self.assertTrue(ids, "An empty page must not return a continuation cursor")
            self.assertIs(type(page.next_cursor.before_id), int)
            self.assertEqual(page.next_cursor.before_id, ids[-1])
            # Continuation uses only the cursor, exercising filter inheritance.
            page = self.listing(source)(cursor=page.next_cursor, limit=limit)
        self.fail("Cursor traversal did not reach the final page")

    def test_positive_integer_and_ascii_digit_boundaries_use_normalized_numeric_sql(self):
        for source, alias in (("product", "r"), ("stock", "m")):
            all_ids = self.expected_ids(source)
            boundary = all_ids[len(all_ids) // 2]
            expected = [history_id for history_id in all_ids if history_id < boundary][:7]
            for value in (boundary, str(boundary), f"000{boundary}", f"  {boundary}  ",
                          "0" * 5000 + str(boundary)):
                with self.subTest(source=source, value=str(value)[:40]):
                    statements = []
                    self.store._connection.set_trace_callback(statements.append)
                    try:
                        page = self.listing(source)(cursor=HistoryCursor(source, value), limit=7)
                    finally:
                        self.store._connection.set_trace_callback(None)
                    self.assertEqual([item.id for item in page.items], expected)
                    self.assertTrue(any(re.search(rf"\b{alias}\.id\s*<\s*{boundary}\b", sql)
                                        for sql in statements), statements)

    def test_smallest_and_largest_positive_boundaries_are_accepted(self):
        for source in ("product", "stock"):
            for value, boundary in ((1, 1), (" 0001 ", 1),
                                    (MAX_INTEGER, MAX_INTEGER),
                                    (str(MAX_INTEGER), MAX_INTEGER)):
                with self.subTest(source=source, value=value):
                    page = self.listing(source)(cursor=HistoryCursor(source, value), limit=7)
                    expected = [history_id for history_id in self.expected_ids(source)
                                if history_id < boundary][:7]
                    self.assertEqual([item.id for item in page.items], expected)
                    if boundary == 1:
                        self.assertIsNone(page.next_cursor)

    def test_invalid_boundaries_raise_validation_error_before_querying(self):
        invalid = (True, False, IntegerSubclass(1), 0, -1, 1.0, 0.5,
                   "0", "000", "-1", "+1", "1.0", "１", "١", "²", "", " ",
                   "\t1", "1\n", "\r1", "1\v", "\f1", "\u00a01", "1\u2003",
                   "\u30001", "1 2", MAX_INTEGER + 1, str(MAX_INTEGER + 1),
                   "9" * 5000, [], {})
        for source in ("product", "stock"):
            for value in invalid:
                with self.subTest(source=source, value=repr(value)[:60]):
                    statements = []
                    self.store._connection.set_trace_callback(statements.append)
                    try:
                        with self.assertRaises(ValidationError):
                            self.listing(source)(cursor=HistoryCursor(source, value))
                    finally:
                        self.store._connection.set_trace_callback(None)
                    self.assertEqual(statements, [])

    def test_none_boundary_starts_at_first_page_and_preserves_filters(self):
        for source in ("product", "stock"):
            for filtered in (False, True):
                with self.subTest(source=source, filtered=filtered):
                    filters = self.filters(source) if filtered else {}
                    page = self.listing(source)(cursor=HistoryCursor(source, None, **filters), limit=7)
                    self.assertEqual([item.id for item in page.items],
                                     self.expected_ids(source, filtered)[:7])
                    self.assertIsNotNone(page.next_cursor)
                    self.assertIs(type(page.next_cursor.before_id), int)

    def test_all_page_sizes_traverse_unfiltered_histories_without_gaps_or_duplicates(self):
        for source in ("product", "stock"):
            expected = self.expected_ids(source)
            self.assertGreater(len(expected), 50)
            for limit in (1, 2, 7, 50):
                with self.subTest(source=source, limit=limit):
                    self.assertEqual(self.collect_pages(source, limit), expected)

    def test_all_page_sizes_preserve_filtered_histories_without_gaps_or_duplicates(self):
        for source in ("product", "stock"):
            expected = self.expected_ids(source, filtered=True)
            self.assertGreater(len(expected), 50)
            for limit in (1, 2, 7, 50):
                with self.subTest(source=source, limit=limit):
                    self.assertEqual(self.collect_pages(source, limit, filtered=True), expected)

    def assert_new_insert_does_not_change_remaining_pages(self, filtered):
        for source in ("product", "stock"):
            for limit in (1, 2, 7, 50):
                with self.subTest(source=source, limit=limit, filtered=filtered):
                    expected = self.expected_ids(source, filtered)
                    first = self.listing(source)(
                        limit=limit, **(self.filters(source) if filtered else {}))
                    self.assertIsNotNone(first.next_cursor)
                    with self.store._connection:
                        if source == "product":
                            self.append_revision("A", f"ページ取得後-{limit}")
                        else:
                            self.append_movement("A")
                    self.assertEqual(self.collect_pages(
                        source, limit, filtered=filtered, first_page=first), expected)
                    # A fresh traversal includes the new matching record.
                    self.assertEqual(self.collect_pages(source, limit, filtered=filtered),
                                     self.expected_ids(source, filtered))

    def test_new_insert_during_unfiltered_traversal_appears_only_in_fresh_traversal(self):
        self.assert_new_insert_does_not_change_remaining_pages(filtered=False)

    def test_new_matching_insert_during_filtered_traversal_appears_only_in_fresh_traversal(self):
        self.assert_new_insert_does_not_change_remaining_pages(filtered=True)


if __name__ == "__main__":
    unittest.main()
