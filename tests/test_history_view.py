"""履歴表示とページ状態をGUIなしで検証する。DBは専用一時ファイルだけ。"""

from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from history_view import (
    HistoryPager, format_jst, movement_label, product_details, product_row,
    reason_label, signed_quantity, stock_details, stock_row, value_text,
)
from inventory import (
    HistoryCursor, HistoryPage, InventoryStore, ProductHistory, ProductSnapshot,
    ValidationError,
)


WORKSPACE = Path(__file__).resolve().parents[1]


def movement(**changes):
    values = dict(
        id=27, product_code="A", name="当時の商品名", kind="receipt",
        quantity_delta=14, business_date="2026-10-29",
        recorded_at="2026-10-28T23:35:00Z", receive_cases=2,
        receive_bottles=2, case_size_at_receipt=6, reason=None,
        reversal_of_id=None, reversal_of_kind=None, reversal_id=None,
        is_cancelled=False, stock_before=5, stock_after=19,
    )
    values.update(changes)
    return SimpleNamespace(**values)


class HistoryFormattingTests(unittest.TestCase):
    def setUp(self):
        self.created = ProductHistory(
            1, "A", "create", "2026-10-29", "2026-10-29T09:35:00Z", None,
            ProductSnapshot("登録時の商品名", 6, 3),
        )

    def test_jst_example(self):
        self.assertEqual(format_jst("2026-10-29T09:35:00Z"), "2026-10-29 18:35")

    def test_jst_crosses_midnight(self):
        self.assertEqual(format_jst("2026-10-29T15:00:00Z"), "2026-10-30 00:00")

    def test_jst_crosses_month_and_year(self):
        self.assertEqual(format_jst("2026-12-31T23:59:59Z"), "2027-01-01 08:59")

    def test_jst_accepts_iso_offset_and_fractional_seconds(self):
        self.assertEqual(format_jst("2026-10-29T14:59:59.123456+00:00"),
                         "2026-10-29 23:59")

    def test_missing_and_invalid_timestamp_are_not_inferred(self):
        self.assertEqual(format_jst(None), "なし")
        self.assertEqual(format_jst("invalid"), "invalid")
        self.assertEqual(format_jst("2026-10-29T15:00:00"), "2026-10-29T15:00:00")

    def test_product_row_fields_use_snapshot_and_leave_business_date_unchanged(self):
        history = replace(self.created, recorded_at="2026-10-29T23:00:00Z")
        self.assertEqual(product_row(history),
                         ("2026-10-29", "2026-10-30 08:00", "A", "登録時の商品名", "登録"))

    def test_create_detail_has_no_before_values(self):
        details = dict(product_details(self.created))
        self.assertEqual(details["商品コード"], "A")
        self.assertEqual(details["操作区分"], "登録")
        self.assertEqual(details["業務日付"], "2026-10-29")
        self.assertEqual(details["記録日時（日本時間）"], "2026-10-29 18:35")
        for label in ("商品名", "ケース入数", "発注点"):
            self.assertEqual(details[f"変更前の{label}"], "なし")
        self.assertEqual((details["変更後の商品名"], details["変更後のケース入数"],
                          details["変更後の発注点"]), ("登録時の商品名", "6", "3"))

    def test_migration_detail_has_no_before_values(self):
        details = dict(product_details(replace(self.created, operation="migration")))
        self.assertEqual(details["操作区分"], "移行")
        self.assertEqual(details["変更前の商品名"], "なし")

    def test_update_detail_has_both_snapshots(self):
        updated = replace(self.created, operation="update", before=self.created.after,
                          after=ProductSnapshot("変更後名", 12, 0))
        details = dict(product_details(updated))
        self.assertEqual(details["操作区分"], "更新")
        self.assertEqual((details["変更前の商品名"], details["変更前のケース入数"],
                          details["変更前の発注点"]), ("登録時の商品名", "6", "3"))
        self.assertEqual((details["変更後の商品名"], details["変更後のケース入数"],
                          details["変更後の発注点"]), ("変更後名", "12", "0"))

    def test_stock_row_fields_and_positive_sign(self):
        self.assertEqual(stock_row(movement()),
                         ("2026-10-29", "2026-10-29 08:35", "A", "当時の商品名",
                          "入荷", "+14", "未取消"))

    def test_signed_delta_negative_zero_and_missing(self):
        self.assertEqual(signed_quantity(-3), "-3")
        self.assertEqual(signed_quantity(0), "0")
        self.assertEqual(signed_quantity(None), "なし")

    def test_each_stock_movement_kind(self):
        for kind, label in (("opening", "初期在庫"), ("receipt", "入荷"),
                            ("shipment", "出荷"), ("adjustment", "在庫調整")):
            with self.subTest(kind=kind):
                self.assertEqual(movement_label(movement(kind=kind)), label)

    def test_receipt_and_shipment_reversals_are_distinct(self):
        for original, label, delta in (("receipt", "入荷取消", -14),
                                       ("shipment", "出荷取消", 14)):
            with self.subTest(original=original):
                item = movement(kind="reversal", reversal_of_kind=original,
                                quantity_delta=delta, reversal_of_id=26)
                self.assertEqual(movement_label(item), label)
                self.assertEqual(stock_row(item)[4], label)
                self.assertEqual(dict(stock_details(item))["履歴種別"], label)

    def test_missing_reversal_kind_is_not_guessed_from_delta(self):
        self.assertEqual(movement_label(movement(kind="reversal", quantity_delta=-14)),
                         "取消（元履歴種別：なし）")

    def test_cancelled_original_shows_state_and_link(self):
        item = movement(is_cancelled=True, reversal_id=28)
        self.assertEqual(stock_row(item)[6], "取消済み")
        details = dict(stock_details(item))
        self.assertEqual(details["取消済み"], "はい")
        self.assertEqual(details["取消履歴ID"], "28")

    def test_stock_detail_has_balance_receipt_breakdown_and_ids(self):
        details = dict(stock_details(movement()))
        self.assertEqual(details, {
            "商品コード": "A", "履歴時点の商品名": "当時の商品名", "履歴ID": "27",
            "履歴種別": "入荷", "業務日付": "2026-10-29",
            "記録日時（日本時間）": "2026-10-29 08:35", "増減数量": "+14",
            "操作前の在庫数": "5", "操作後の在庫数": "19",
            "入荷時のケース数": "2", "入荷時のバラ数量": "2", "当時のケース入数": "6",
            "在庫調整理由": "なし", "元履歴ID": "なし", "取消履歴ID": "なし",
            "取消済み": "いいえ",
        })

    def test_unrecorded_receipt_fields_are_none_even_on_reversal(self):
        item = movement(kind="reversal", reversal_of_kind="receipt", reversal_of_id=26,
                        receive_cases=None, receive_bottles=None, case_size_at_receipt=None)
        details = dict(stock_details(item))
        for label in ("入荷時のケース数", "入荷時のバラ数量", "当時のケース入数"):
            self.assertEqual(details[label], "なし")
        self.assertEqual(details["元履歴ID"], "26")

    def test_all_adjustment_reason_labels(self):
        for code, label in (("INVENTORY_COUNT", "棚卸差異"), ("DAMAGE", "破損"),
                            ("DISPOSAL", "廃棄"), ("OTHER", "その他")):
            with self.subTest(code=code):
                self.assertEqual(reason_label(code), label)
                self.assertEqual(dict(stock_details(movement(reason=code)))["在庫調整理由"], label)

    def test_unknown_reason_is_displayed_unchanged(self):
        self.assertEqual(reason_label("FUTURE_REASON"), "FUTURE_REASON")

    def test_zero_and_empty_recorded_values_are_not_replaced_with_none(self):
        self.assertEqual(value_text(0), "0")
        self.assertEqual(value_text(""), "")
        self.assertEqual(value_text(None), "なし")


class HistoryPagerTests(unittest.TestCase):
    @staticmethod
    def loader_for(count):
        rows = tuple(SimpleNamespace(id=number) for number in range(count, 0, -1))

        def load(*, limit, cursor, **filters):
            before = cursor.before_id if cursor else count + 1
            remaining = tuple(row for row in rows if row.id < before)
            items = remaining[:limit]
            following = (HistoryCursor("stock", items[-1].id, **filters)
                         if len(remaining) > limit else None)
            return HistoryPage(items, following)

        return Mock(side_effect=load)

    def check_boundary(self, count, page_sizes):
        loader = self.loader_for(count)
        pager = HistoryPager(loader)
        pager.search()
        collected = []
        for index, expected_size in enumerate(page_sizes):
            self.assertEqual(len(pager.items), expected_size)
            self.assertEqual(pager.page_number, index + 1)
            self.assertEqual(pager.has_previous, index > 0)
            self.assertEqual(pager.has_next, index < len(page_sizes) - 1)
            collected.extend(item.id for item in pager.items)
            pager.next()
        self.assertEqual(collected, list(range(count, 0, -1)))
        for call in loader.call_args_list:
            self.assertEqual(call.kwargs["limit"], 50)

    def test_zero_rows(self):
        self.check_boundary(0, [0])

    def test_exactly_50_rows_disables_next(self):
        self.check_boundary(50, [50])

    def test_51_rows(self):
        self.check_boundary(51, [50, 1])

    def test_exactly_100_rows_disables_next_on_second_page(self):
        self.check_boundary(100, [50, 50])

    def test_101_rows(self):
        self.check_boundary(101, [50, 50, 1])

    def test_125_rows(self):
        self.check_boundary(125, [50, 50, 25])

    def test_next_previous_and_first_page_buttons(self):
        loader = self.loader_for(125)
        pager = HistoryPager(loader)
        pager.search()
        first = pager.items
        pager.next()
        second = pager.items
        pager.next()
        pager.previous()
        self.assertEqual(pager.items, second)
        pager.previous()
        self.assertEqual(pager.items, first)
        count = loader.call_count
        pager.previous()
        self.assertEqual(loader.call_count, count)
        self.assertFalse(pager.has_previous)

    def test_refresh_resets_page_and_preserves_filters(self):
        loader = self.loader_for(125)
        pager = HistoryPager(loader)
        filters = dict(product_code="A", kind="receipt", date_start="2026-10-01",
                       date_end="2026-10-29")
        pager.search(**filters)
        first = pager.items
        pager.next()
        pager.refresh()
        self.assertEqual(pager.items, first)
        self.assertEqual(pager.page_number, 1)
        self.assertFalse(pager.has_previous)
        self.assertEqual(pager.filters, filters)
        self.assertEqual(loader.call_args.kwargs,
                         dict(**filters, limit=50, cursor=None))

    def test_research_even_with_same_filters_discards_previous_cursors(self):
        pager = HistoryPager(self.loader_for(125))
        pager.search(product_code="A")
        pager.next()
        pager.search(product_code="A")
        self.assertEqual(pager.page_number, 1)
        self.assertFalse(pager.has_previous)

    def test_condition_change_replaces_filters(self):
        pager = HistoryPager(self.loader_for(125))
        pager.search(product_code="A", kind="receipt")
        pager.next()
        pager.search(product_code="B", kind=None)
        self.assertEqual(pager.filters, {"product_code": "B", "kind": None})
        self.assertEqual(pager.page_number, 1)

    def test_filters_property_cannot_modify_search_conditions(self):
        pager = HistoryPager(self.loader_for(51))
        pager.search(product_code="A")
        pager.filters["product_code"] = "B"
        self.assertEqual(pager.filters, {"product_code": "A"})

    def test_input_edit_invalidates_without_query_and_keeps_last_filters(self):
        loader = self.loader_for(125)
        pager = HistoryPager(loader)
        pager.search(product_code="A")
        pager.next()
        count = loader.call_count
        pager.invalidate()
        self.assertEqual(loader.call_count, count)
        self.assertEqual(pager.items, ())
        self.assertEqual(pager.page_number, 1)
        self.assertFalse(pager.has_next)
        self.assertFalse(pager.has_previous)
        self.assertEqual(pager.filters, {"product_code": "A"})

    def test_failed_search_preserves_last_successful_state(self):
        loader = self.loader_for(125)
        pager = HistoryPager(loader)
        pager.search(product_code="A")
        pager.next()
        items = pager.items
        loader.side_effect = ValidationError("入力エラー")
        with self.assertRaises(ValidationError):
            pager.search(product_code="B")
        self.assertEqual(pager.items, items)
        self.assertEqual(pager.page_number, 2)
        self.assertEqual(pager.filters, {"product_code": "A"})

    def test_failed_next_previous_refresh_preserve_navigation(self):
        for action in ("next", "previous", "refresh"):
            with self.subTest(action=action):
                loader = self.loader_for(125)
                pager = HistoryPager(loader)
                pager.search(product_code="A")
                pager.next()
                state = (pager.items, pager.page_number, pager.has_next, pager.has_previous)
                loader.side_effect = sqlite3.OperationalError("読み取り失敗")
                with self.assertRaises(sqlite3.Error):
                    getattr(pager, action)()
                self.assertEqual((pager.items, pager.page_number, pager.has_next,
                                  pager.has_previous), state)


class HistoryViewApiIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-history-view-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.store = InventoryStore(Path(directory.name) / "history-view.sqlite3")
        self.addCleanup(self.store.close)
        self.store.add_product("A", "初期商品名", 6, 0)

    def test_real_product_and_stock_apis_match_all_page_boundaries(self):
        revision_count, movement_count = 1, 0
        for total in (50, 51, 100, 101, 125):
            while revision_count < total:
                self.store.update_product("A", f"商品名{revision_count}", 6, 0)
                revision_count += 1
            while movement_count < total:
                self.store.receive("A", 0, 1)
                movement_count += 1
            for source in ("product", "stock"):
                with self.subTest(total=total, source=source):
                    loader = (self.store.list_product_history if source == "product"
                              else self.store.list_stock_history)
                    pager = HistoryPager(loader)
                    pager.search(product_code="A")
                    seen = []
                    remaining = total
                    while True:
                        self.assertEqual(len(pager.items), min(50, remaining))
                        seen.extend(item.id for item in pager.items)
                        remaining -= len(pager.items)
                        self.assertEqual(pager.has_next, remaining > 0)
                        if not pager.has_next:
                            break
                        pager.next()
                    self.assertEqual(len(seen), total)
                    self.assertEqual(len(set(seen)), total)
                    self.assertEqual(seen, sorted(seen, reverse=True))

    def test_real_product_search_zero_rows(self):
        pager = HistoryPager(self.store.list_product_history)
        pager.search(product_code="MISSING")
        self.assertEqual(pager.items, ())
        self.assertFalse(pager.has_next)
        self.assertFalse(pager.has_previous)

    def test_real_cursor_api_pages_do_not_duplicate_after_new_history(self):
        for _ in range(125):
            self.store.receive("A", 0, 1)
        pager = HistoryPager(self.store.list_stock_history)
        pager.search(product_code="A")
        first_ids = [item.id for item in pager.items]
        self.store.receive("A", 0, 1)
        pager.next()
        second_ids = [item.id for item in pager.items]
        pager.next()
        third_ids = [item.id for item in pager.items]
        ids = first_ids + second_ids + third_ids
        self.assertEqual(ids, list(range(125, 0, -1)))
        self.assertEqual(len(ids), len(set(ids)))
        self.assertFalse(pager.has_next)
        pager.refresh()
        self.assertEqual(pager.items[0].id, 126)
        self.assertFalse(pager.has_previous)

    def test_historical_product_and_stock_names_survive_later_rename(self):
        self.store.receive("A", 1, 0)
        revision = self.store.list_product_history("A").items[0]
        receipt = self.store.list_stock_history(product_code="A").items[0]
        self.store.update_product("A", "現在の商品名", 12, 5)
        self.assertEqual(product_row(revision)[3], "初期商品名")
        self.assertEqual(stock_row(receipt)[3], "初期商品名")
        self.assertEqual(dict(stock_details(self.store.get_stock_history(receipt.id)))
                         ["履歴時点の商品名"], "初期商品名")
        self.assertEqual(dict(product_details(self.store.get_product_history(revision.id)))
                         ["変更後の商品名"], "初期商品名")

    def test_real_date_filter_is_inclusive_and_zero_result_is_valid(self):
        for day in ("2026-10-01", "2026-10-02", "2026-10-03"):
            with patch("schema.current_timestamps", return_value=(day, day + "T00:00:00Z")):
                self.store.receive("A", 0, 1)
        pager = HistoryPager(self.store.list_stock_history)
        pager.search(product_code="A", kind="receipt", date_start="2026-10-01",
                     date_end="2026-10-02")
        self.assertEqual([item.business_date for item in pager.items],
                         ["2026-10-02", "2026-10-01"])
        pager.search(product_code="MISSING", kind="receipt")
        self.assertEqual(pager.items, ())
        self.assertFalse(pager.has_next)
        self.assertFalse(pager.has_previous)


if __name__ == "__main__":
    unittest.main()
