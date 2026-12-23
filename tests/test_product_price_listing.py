"""可視画面を作らず、実際の一覧表示処理・一時DB・非表示Tkの文字幅を検証する。"""

import ast
from dataclasses import replace
import inspect
from types import MethodType, SimpleNamespace
import sqlite3
import textwrap
import tkinter as tk
from tkinter import font, ttk
import unittest
from unittest.mock import Mock, patch

from app import InventoryApp
from inventory import CSV_COLUMNS, PRICED_CSV_COLUMNS, MAX_INTEGER, Product, SalePriceUpdate
from tests import test_lifecycle_gui as lifecycle_cases, test_price_csv as price_cases
from tests.test_price_csv_gui import Value


class ListingTree:
    """値数を必ず検査し、実コールバックのinsertとitemの双方を記録する。"""

    def __init__(self, columns):
        self.columns = columns
        self.rows = {}
        self.selected = ()

    def get_children(self):
        return tuple(self.rows)

    def delete(self, *codes):
        for code in codes:
            del self.rows[code]
        self.selected = ()

    def _values(self, values):
        assert len(values) == len(self.columns), (self.columns, values)
        return tuple(values)

    def insert(self, parent, position, *, iid, values, tags):
        assert iid not in self.rows
        self.rows[iid] = {"values": self._values(values), "tags": tags}

    def item(self, code, **options):
        if "values" in options:
            options["values"] = self._values(options["values"])
        self.rows[code].update(options)
        return self.rows[code]

    def selection(self):
        return self.selected

    def selection_set(self, code):
        self.selected = (code,)

    def focus(self, code):
        self.focused = code

    def see(self, code):
        self.seen = code


class ProductPriceListingTests(unittest.TestCase):
    snapshot = price_cases.PriceCsvTests.snapshot
    csv = price_cases.PriceCsvTests.csv
    assert_protected = price_cases.PriceCsvTests.assert_protected

    def setUp(self):
        price_cases.PriceCsvTests.setUp(self)
        options, _, _, _ = lifecycle_cases.LifecycleLayoutConfigurationTests().configured_listing(4)
        self.app = SimpleNamespace(store=self.store, tree=ListingTree(options["columns"]),
            _sales_enabled=True, _lifecycle_enabled=True, _procurement_enabled=True,
            _stock_operation_active=False, _csv_active=False, _price_csv_blocked=False,
            _editing_code=None, _loaded_product=None, _products={}, _history_windows={},
            _movement_widgets=(), _lifecycle_buttons=(), backup_manager=None,
            _set_product_controls=Mock(), _set_shipment_controls=Mock(),
            _show_success=Mock(), _show_error=Mock(), _reload_after_conflict=Mock())
        for name in ("search_var", "count_var", "status_var", "code_var", "name_var", "case_size_var",
                     "reorder_point_var", "master_price_var", "editor_title_var", "selected_var",
                     "stock_var", "stock_number_var", "case_number_var", "ship_quantity_var",
                     "shipment_kind_var", "shipment_price_var", "shipment_reason_var"):
            setattr(self.app, name, Value())
        self.app.include_inactive_var = Value(False)
        for name in ("code_entry", "save_button", "selected_label", "stock_line", "csv_import_button",
                     "csv_template_button", "backup_button", "procurement_button", "price_csv_button"):
            setattr(self.app, name, Mock())
        for name in ("_product_values", "refresh_products", "refresh_after_stock_change", "_on_select",
                     "_show_product", "_show_new_form", "_show_stock", "_clear_quantities", "save_product",
                     "begin_stock_operation", "end_stock_operation", "_has_unsaved_price_csv_input",
                     "import_csv", "import_sale_prices_csv"):
            setattr(self.app, name, MethodType(getattr(InventoryApp, name), self.app))
        self.app.refresh_products()
        self.select("A")
        for target in ("app.messagebox.askyesno", "app.show_stock_error"):
            popup = patch(target, return_value=True)
            popup.start()
            self.addCleanup(popup.stop)

    def select(self, code):
        self.app.tree.selection_set(code)
        self.app._on_select()

    def row(self, code):
        return dict(zip(self.app.tree.columns, self.app.tree.rows[code]["values"]))

    def test_all_versions_use_real_value_generation_with_matching_columns(self):
        for version in (1, 2, 3, 4):
            options, _, _, _ = lifecycle_cases.LifecycleLayoutConfigurationTests().configured_listing(version)
            view = SimpleNamespace(_sales_enabled=version >= 3, _lifecycle_enabled=version == 4)
            for price, expected in ((None, "未設定"), (0, "0円"), (1280, "1,280円"),
                                    (10000, "10,000円"), (MAX_INTEGER, f"{MAX_INTEGER:,}円")):
                with self.subTest(version=version, price=price):
                    product = Product("ZZQ000", "商品", 6, 2, 1, price)
                    values = InventoryApp._product_values(view, product)
                    self.assertEqual(len(values), len(options["columns"]))
                    rendered = dict(zip(options["columns"], values))
                    self.assertEqual(rendered["code"], product.code)
                    self.assertEqual(rendered["stock"], product.stock)
                    self.assertEqual(rendered["state"], "要発注")
                    if version >= 3:
                        self.assertEqual(rendered["sale_price"], expected)
                    else:
                        self.assertEqual(values, ("ZZQ000", "商品", 6, 1, 2, "要発注"))
                    if version == 4:
                        self.assertEqual(rendered["active"], "有効")

    def test_search_selection_and_inactive_filter_keep_master_prices(self):
        self.store.deactivate_product("B")
        self.app.search_var.set("鉛筆")
        self.app.refresh_products()
        self.assertEqual(self.app.tree.get_children(), ())
        self.app.include_inactive_var.set(True)
        self.app.refresh_products()
        self.select("B")
        self.assertEqual(self.app.tree.get_children(), ("B",))
        self.assertEqual(self.row("B")["sale_price"], "200円")
        self.assertEqual(self.row("B")["active"], "無効")
        self.assertEqual(self.app.master_price_var.get(), "200")
        self.assertEqual(self.app._loaded_product, self.store.get_product("B"))
        self.app.search_var.set("A")
        self.app.refresh_products()
        self.assertEqual(self.app.tree.get_children(), ("A",))
        self.assertEqual(self.row("A")["sale_price"], "100円")

    def test_individual_registration_edit_and_clear_refresh_real_listing(self):
        self.app._show_new_form()
        for variable, value in ((self.app.code_var, "NEW"), (self.app.name_var, "新商品"),
                                (self.app.case_size_var, "6"), (self.app.reorder_point_var, "0"),
                                (self.app.master_price_var, "1280")):
            variable.set(value)
        self.app.save_product()
        self.assertEqual(self.row("NEW")["sale_price"], "1,280円")
        self.assertEqual(self.app.tree.selection(), ("NEW",))
        for price, expected in (("0", "0円"), ("", "未設定")):
            before = self.snapshot()
            self.app.master_price_var.set(price)
            self.app.save_product()
            self.assertEqual(self.row("NEW")["sale_price"], expected)
            self.assertEqual(self.app.tree.selection(), ("NEW",))
            self.assert_protected(before)
        self.app._show_error.assert_not_called()

    def test_original_csv_callbacks_render_five_and_six_column_products(self):
        for columns, body, code, expected in (
                (CSV_COLUMNS, "NEW5,旧CSV,6,0,1\n", "NEW5", "未設定"),
                (PRICED_CSV_COLUMNS, "NEW6,新CSV,6,0,1,1280\n", "NEW6", "1,280円"),
                (PRICED_CSV_COLUMNS, "ZERO,ゼロ円,6,0,1,0\n", "ZERO", "0円")):
            path = self.csv(columns, body)
            with patch("app.filedialog.askopenfilename", return_value=str(path)):
                self.app.import_csv()
            self.assertEqual(self.row(code)["sale_price"], expected)
            self.assertEqual(self.row(code)["stock"], 1)
            self.assertEqual(self.app.tree.selection(), ("A",))
        self.app._show_error.assert_not_called()

    def test_price_csv_update_refreshes_set_keep_clear_and_preserves_other_history_drafts(self):
        self.store.update_product("C", "赤ペン", 6, 0, sale_unit_price_yen=300)
        plan = self.store.prepare_sale_price_update((SalePriceUpdate(2, "A", 1280, "設定"),
            SalePriceUpdate(3, "B", None, "維持"), SalePriceUpdate(4, "C", None, "未設定化")))
        before = self.snapshot()
        product_history, stock_history = Mock(), Mock()
        product_history.reload_after_stock_change.return_value = True
        draft = Value("175")
        stock_history.reload_after_stock_change.side_effect = lambda: draft.set("")
        self.app._history_windows = {"product": product_history, "stock": stock_history}
        with patch("app.choose_sale_price_update", return_value=plan):
            self.app.import_sale_prices_csv()
        self.assertEqual([self.row(code)["sale_price"] for code in ("A", "B", "C")],
                         ["1,280円", "200円", "未設定"])
        self.assertEqual(self.app.tree.selection(), ("A",))
        self.assertEqual(self.app.master_price_var.get(), "1280")
        self.assert_protected(before)
        self.assertEqual(len(self.snapshot()["product_revisions"]), len(before["product_revisions"]) + 2)
        self.assertEqual(draft.get(), "175")
        stock_history.reload_after_stock_change.assert_not_called()
        product_history.reload_after_stock_change.assert_called_once()

    def test_display_uses_master_price_and_never_writes_or_changes_past_sales(self):
        self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=27)
        self.store.update_product("A", "ノート", 6, 2, sale_unit_price_yen=1280)
        summary = self.store.sales_summary()
        before, statements = self.snapshot(), []
        self.store._connection.set_trace_callback(statements.append)
        try:
            self.app.refresh_products()
            self.select("A")
            self.app._product_values(self.store.get_product("A"))
        finally:
            self.store._connection.set_trace_callback(None)
        self.assertEqual(self.row("A")["sale_price"], "1,280円")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.sales_summary(), summary)
        self.assertTrue(statements)
        self.assertTrue(all(statement.lstrip().upper().startswith("SELECT") for statement in statements))

    def test_item_update_uses_latest_price_without_discarding_unsaved_master_edits(self):
        self.app.name_var.set("編集中の商品名")
        self.app.master_price_var.set("999")
        loaded = self.app._loaded_product
        self.store.update_product("A", "ノート", 6, 2, sale_unit_price_yen=880)
        product = self.store.receive("A", 0, 1)
        before = self.snapshot()
        self.assertTrue(self.app.refresh_after_stock_change(product, preserve_edits=True))
        self.assertEqual(self.row("A")["sale_price"], "880円")
        self.assertEqual(self.row("A")["stock"], 9)
        self.assertEqual(self.app.name_var.get(), "編集中の商品名")
        self.assertEqual(self.app.master_price_var.get(), "999")
        self.assertEqual(self.app._loaded_product, replace(loaded, stock=9))
        self.assertEqual(self.app.tree.selection(), ("A",))
        self.assertEqual(self.snapshot(), before)

    def test_long_names_and_maximum_prices_do_not_change_column_count_or_data(self):
        self.store.update_product("A", "長い商品名" * 1000, 6, 2, sale_unit_price_yen=MAX_INTEGER)
        before = self.snapshot()
        self.app.refresh_products()
        self.assertEqual(self.row("A")["sale_price"], f"{MAX_INTEGER:,}円")
        self.assertEqual(self.row("A")["name"], "長い商品名" * 1000)
        self.assertEqual(len(self.app.tree.rows["A"]["values"]), 8)
        self.assertEqual(self.snapshot(), before)

    def test_unsaved_master_input_blocks_price_csv_without_clearing_listing(self):
        self.app.master_price_var.set("999")
        before = self.snapshot()
        rows = dict(self.app.tree.rows)
        with patch("app.choose_sale_price_update") as choose:
            self.app.import_sale_prices_csv()
        choose.assert_not_called()
        self.assertEqual(self.app.tree.rows, rows)
        self.assertEqual(self.app.master_price_var.get(), "999")
        self.assertEqual(self.snapshot(), before)

    def test_real_list_read_failure_after_commit_is_not_replayed(self):
        plan = self.store.prepare_sale_price_update((SalePriceUpdate(2, "A", 1280, "設定"),))
        with patch("app.choose_sale_price_update", return_value=plan) as choose, \
                patch.object(self.store, "list_products", side_effect=sqlite3.OperationalError("読込失敗")):
            self.app.import_sale_prices_csv()
            self.app.import_sale_prices_csv()
        self.assertEqual(self.store.get_product("A").sale_unit_price_yen, 1280)
        choose.assert_called_once()
        self.assertTrue(self.app._price_csv_blocked)
        self.assertIn("更新は完了", str(self.app._show_error.call_args.args[0]))
        self.app._show_success.assert_not_called()


class ProductPriceFontBudgetTests(unittest.TestCase):
    """表示しないTkで文字とスクロールバーを計測し、実画面bboxとは区別する。"""

    @classmethod
    def setUpClass(cls):
        cls.root = tk.Tk()
        cls.root.withdraw()
        cls.addClassCleanup(cls.root.destroy)
        font.nametofont("TkDefaultFont", root=cls.root).configure(family="Yu Gothic UI", size=10)
        font.nametofont("TkTextFont", root=cls.root).configure(family="Yu Gothic UI", size=10)
        cls.style = ttk.Style(cls.root)

    def test_actual_fonts_fit_all_headings_samples_and_maximum_price(self):
        heading = font.Font(root=self.root, font=self.style.lookup("Treeview.Heading", "font"))
        cell = font.Font(root=self.root, font=self.style.lookup("Treeview", "font"))
        padding = [self.root.winfo_pixels(str(value)) for value in
                   self.root.tk.splitlist(self.style.lookup("Treeview.Heading", "padding") or "0")]
        horizontal = 2 * padding[0] if len(padding) < 3 else padding[0] + padding[2]
        border = self.root.winfo_pixels(str(self.style.lookup("Treeview.Heading", "borderwidth") or 0))
        inset = max(8, horizontal + 2 * border)
        samples = {"code": ("ZZQ001", "WWWWWW"), "name": ("商品名表示確認",),
            "sale_price": ("未設定", "0円", "1,280円", "10,000円", f"{MAX_INTEGER:,}円"),
            "case_size": ("999999",), "stock": ("999999",), "reorder_point": ("999999",),
            "state": ("要発注",), "active": ("有効", "無効")}
        for version in (3, 4):
            _, columns, headings, _ = lifecycle_cases.LifecycleLayoutConfigurationTests().configured_listing(version)
            for key, column in columns.items():
                with self.subTest(version=version, column=key):
                    self.assertLessEqual(heading.measure(headings[key]) + inset, column["width"])
                    for sample in samples[key]:
                        self.assertLessEqual(cell.measure(sample) + 8, column["width"])
        self.assertFalse(self.root.winfo_ismapped())

    def test_compact_width_budget_includes_real_scrollbar_and_reserved_tree_insets(self):
        scrollbar = ttk.Scrollbar(self.root, orient="vertical")
        self.addCleanup(scrollbar.destroy)
        measured_scrollbar = scrollbar.winfo_reqwidth()
        self.assertGreater(measured_scrollbar, 0)
        for version in (3, 4):
            options, columns, _, body = lifecycle_cases.LifecycleLayoutConfigurationTests().configured_listing(version)
            total = sum(column["width"] for column in columns.values())
            self.assertEqual(options["height"], 6)
            for width in (960, 940):
                with self.subTest(version=version, width=width):
                    # 未表示ウィジェットの枠実寸ではなく、枠・内側余白を12px予約した予算。
                    available = width - 2 * body["padding"] - measured_scrollbar - 12
                    self.assertLessEqual(total, available)
            self.assertEqual([key for key, column in columns.items() if column["stretch"]], ["name"])
            self.assertTrue(all(column["minwidth"] <= column["width"] for column in columns.values()))
            self.assertNotIn("displaycolumns", options)
        self.assertFalse(self.root.winfo_ismapped())

    def test_real_unmapped_tree_retains_full_long_values_without_expanding_columns(self):
        builder = ast.parse(textwrap.dedent(inspect.getsource(InventoryApp._build_widgets))).body[0]
        start = next(index for index, node in enumerate(builder.body)
                     if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                     and node.targets[0].id == "listing")
        end = next(index for index, node in enumerate(builder.body)
                   if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                   and node.targets[0].id == "legend")
        self.root._sales_enabled = self.root._lifecycle_enabled = True
        self.root._on_select = Mock()
        scope = {"self": self.root}
        exec(compile(ast.Module(body=[builder.body[0], *builder.body[start:end]], type_ignores=[]),
                     "unmapped-actual-listing", "exec"), InventoryApp._build_widgets.__globals__, scope)
        self.addCleanup(scope["body"].destroy)
        tree = self.root.tree
        columns = tuple(tree["columns"])
        self.assertEqual(columns, ("code", "name", "sale_price", "case_size", "stock",
                                   "reorder_point", "state", "active"))
        widths = [tree.column(column, "width") for column in columns]
        product = Product("ZZQ001", "長い商品名" * 1000, 6, 2, 1, MAX_INTEGER)
        values = InventoryApp._product_values(self.root, product)
        tree.insert("", "end", iid=product.code, values=values)
        self.assertEqual(tuple(tree.item(product.code, "values")), tuple(str(value) for value in values))
        self.assertEqual([tree.column(column, "width") for column in columns], widths)
        self.assertEqual(sum(widths), 895)
        self.assertEqual(str(tree.column("sale_price", "anchor")), "e")
        self.assertEqual(tree["xscrollcommand"], "")
        self.assertFalse(self.root.winfo_ismapped())
        self.assertFalse(tree.winfo_ismapped())


if __name__ == "__main__":
    unittest.main()
