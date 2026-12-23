"""非表示の実Tkと一時DBで、単価CSVプレビューの列内文字幅を検証する。"""

import ast
import inspect
import textwrap
import tkinter as tk
from tkinter import font, ttk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import price_csv_gui
from inventory import MAX_INTEGER, SALE_PRICE_UPDATE_COLUMNS
from tests import test_price_csv as price_cases
from tests.test_price_csv_gui import Value


class PriceCsvPreviewWidthTests(unittest.TestCase):
    csv = price_cases.PriceCsvTests.csv
    snapshot = price_cases.PriceCsvTests.snapshot

    @classmethod
    def setUpClass(cls):
        cls.root = tk.Tk()
        cls.root.withdraw()
        cls.addClassCleanup(cls.root.destroy)
        font.nametofont("TkDefaultFont", root=cls.root).configure(family="Yu Gothic UI", size=10)
        font.nametofont("TkTextFont", root=cls.root).configure(family="Yu Gothic UI", size=10)

    def setUp(self):
        price_cases.PriceCsvTests.setUp(self)
        self.dialog = object.__new__(price_csv_gui.SalePriceCsvDialog)
        self.dialog.master = SimpleNamespace(store=self.store)
        self.dialog.plan = ()
        self.dialog.confirmed_plan = None
        self.dialog._busy = False
        self.dialog.status_var = Value()
        self.dialog.destroy = Mock()
        for name in ("select_button", "template_button", "confirm_button", "close_button"):
            setattr(self.dialog, name, Mock())
        self.body = ttk.Frame(self.root)
        self.addCleanup(self.body.destroy)
        constructor = ast.parse(textwrap.dedent(inspect.getsource(price_csv_gui.SalePriceCsvDialog.__init__))).body[0]
        start = next(index for index, node in enumerate(constructor.body)
                     if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                     and node.targets[0].id == "columns")
        end = next(index for index, node in enumerate(constructor.body)
                   if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Attribute)
                   and node.targets[0].attr == "status_var")
        self.scope = {"self": self.dialog, "body": self.body}
        exec(compile(ast.Module(body=constructor.body[start:end], type_ignores=[]), "actual-price-preview", "exec"),
             price_csv_gui.__dict__, self.scope)
        errors = patch("price_csv_gui.show_stock_error")
        self.error = errors.start()
        self.addCleanup(errors.stop)

    def set_price(self, code, price):
        product = self.store.get_product(code)
        self.store.update_product(code, product.name, product.case_size, product.reorder_point,
                                  sale_unit_price_yen=price)

    def load(self, body):
        path = self.csv(SALE_PRICE_UPDATE_COLUMNS, body)
        before = self.snapshot()
        with patch("price_csv_gui.filedialog.askopenfilename", return_value=str(path)):
            self.dialog.select_csv()
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.root.winfo_ismapped())
        self.assertFalse(self.dialog.tree.winfo_ismapped())

    def width(self, column):
        return int(self.dialog.tree.column(column, "width"))

    def assert_text_fits(self):
        tree = self.dialog.tree
        style_name = str(tree.cget("style")) or "Treeview"
        style = ttk.Style(tree)
        cell = font.Font(root=tree, font=style.lookup(style_name, "font"))
        heading = font.Font(root=tree, font=style.lookup(style_name + ".Heading", "font"))
        for column, index in (("before", 2), ("after", 3)):
            width = self.width(column)
            self.assertGreaterEqual(width, 130)
            self.assertGreaterEqual(width, heading.measure(tree.heading(column, "text")) + 8)
            for code in tree.get_children():
                text = tree.item(code, "values")[index]
                self.assertGreaterEqual(width, cell.measure(text) + 8, (column, text, width))
            self.assertEqual(int(tree.column(column, "minwidth")), width)
            self.assertFalse(tree.column(column, "stretch"))

    def test_maximum_current_price_fits_without_expanding_normal_after_column(self):
        self.set_price("A", MAX_INTEGER)
        self.load("A,1280,設定\n")
        self.assert_text_fits()
        self.assertEqual(self.dialog.tree.item("0", "values")[2:4], (f"{MAX_INTEGER:,}円", "1,280円"))
        self.assertEqual(self.width("after"), 130)
        self.error.assert_not_called()

    def test_maximum_after_price_fits_without_expanding_normal_current_column(self):
        self.load(f"A,{MAX_INTEGER},設定\n")
        self.assert_text_fits()
        self.assertEqual(self.width("before"), 130)
        self.assertEqual(self.dialog.tree.item("0", "values")[3], f"{MAX_INTEGER:,}円")

    def test_both_columns_fit_maximum_price_including_unchanged_operation(self):
        self.set_price("A", MAX_INTEGER)
        self.load("A,,維持\n")
        self.assert_text_fits()
        self.assertEqual(self.dialog.tree.item("0", "values")[2:4], (f"{MAX_INTEGER:,}円",) * 2)
        self.assertIn("変更なし 1件", self.dialog.status_var.get())

    def test_null_zero_and_normal_prices_preserve_format_and_base_width(self):
        for current, after, operation, expected in (
                (None, "0", "設定", ("未設定（NULL）", "0円")),
                (0, "1280", "設定", ("0円", "1,280円")),
                (1280, "", "未設定化", ("1,280円", "未設定（NULL）"))):
            with self.subTest(current=current, after=after):
                self.set_price("A", current)
                self.load(f"A,{after},{operation}\n")
                self.assert_text_fits()
                self.assertEqual(self.dialog.tree.item("0", "values")[2:4], expected)
                self.assertEqual((self.width("before"), self.width("after")), (130, 130))

    def test_reloading_normal_prices_removes_previous_wide_columns(self):
        self.set_price("A", MAX_INTEGER)
        self.load("A,,維持\n")
        self.assertGreater(self.width("before"), 130)
        self.assertGreater(self.width("after"), 130)
        self.set_price("A", 100)
        with patch.object(self.dialog.tree, "xview_moveto", wraps=self.dialog.tree.xview_moveto) as move:
            self.load("A,1280,設定\n")
        self.assert_text_fits()
        self.assertEqual((self.width("before"), self.width("after")), (130, 130))
        self.assertTrue(move.called)
        self.assertTrue(all(call.args == (0,) for call in move.call_args_list))

    def test_every_row_contributes_independently_to_each_price_column(self):
        self.set_price("A", MAX_INTEGER)
        self.set_price("B", 0)
        self.load(f"A,0,設定\nB,{MAX_INTEGER},設定\nC,,維持\n")
        self.assert_text_fits()
        self.assertIn("対象 3件", self.dialog.status_var.get())
        self.assertIn("更新 2件", self.dialog.status_var.get())
        self.assertIn("変更なし 1件", self.dialog.status_var.get())

    def test_varied_valid_prices_use_the_full_formatted_values(self):
        for price in (1, 12, 999, 1000, 10000, 1000000, MAX_INTEGER - 1, MAX_INTEGER):
            with self.subTest(price=price):
                self.load(f"A,{price},設定\n")
                self.assert_text_fits()
                self.assertEqual(self.dialog.tree.item("0", "values")[3], price_csv_gui.price_text(price))

    def test_actual_style_fonts_and_padding_are_included(self):
        style = ttk.Style(self.root)
        name = "PreviewWidthTest.Treeview"
        style.configure(name, font=("Yu Gothic UI", 20))
        style.configure(name + ".Heading", font=("Yu Gothic UI", 18), padding=(11, 2, 13, 2), borderwidth=2)
        style.configure(name + ".Item", padding=(12, 3, 14, 3), borderwidth=2)
        self.dialog.tree.configure(style=name)
        self.load(f"A,{MAX_INTEGER},設定\n")
        self.assert_text_fits()
        cell = font.Font(root=self.root, font=style.lookup(name, "font"))
        heading = font.Font(root=self.root, font=style.lookup(name + ".Heading", "font"))
        self.assertGreaterEqual(self.width("after"), cell.measure(f"{MAX_INTEGER:,}円") + 12 + 14 + 4)
        self.assertGreaterEqual(self.width("before"), heading.measure("現在の販売単価") + 11 + 13 + 4)

    def test_tk_scaling_changes_are_measured_again_on_reload(self):
        original_scaling = float(self.root.tk.call("tk", "scaling"))
        named_fonts = {name: font.nametofont(name, root=self.root).actual()
                       for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont")}

        def restore():
            self.root.tk.call("tk", "scaling", original_scaling)
            for name, settings in named_fonts.items():
                font.nametofont(name, root=self.root).configure(**settings)

        self.addCleanup(restore)
        self.load(f"A,{MAX_INTEGER},設定\n")
        previous_width = self.width("after")
        # このTkインタープリターだけの倍率変更であり、Windowsの設定は変更しない。
        self.root.tk.call("tk", "scaling", original_scaling * 1.5)
        for name, settings in named_fonts.items():
            font.nametofont(name, root=self.root).configure(**settings)
        self.load(f"A,{MAX_INTEGER},設定\n")
        self.assert_text_fits()
        self.assertGreater(self.width("after"), previous_width)
        cell = font.Font(root=self.root, font=ttk.Style(self.root).lookup("Treeview", "font"))
        self.assertGreaterEqual(self.width("after"), cell.measure(f"{MAX_INTEGER:,}円") + self.root.winfo_pixels("6p"))

    def test_cancel_keeps_previous_plan_and_invalid_file_clears_it_safely(self):
        self.load(f"A,{MAX_INTEGER},設定\n")
        plan, widths = self.dialog.plan, (self.width("before"), self.width("after"))
        with patch("price_csv_gui.filedialog.askopenfilename", return_value=""):
            self.dialog.select_csv()
        self.assertIs(self.dialog.plan, plan)
        self.assertEqual((self.width("before"), self.width("after")), widths)
        self.load("A,not-a-price,設定\n")
        self.assertEqual(self.dialog.plan, ())
        self.assertEqual(self.dialog.tree.get_children(), ())
        self.assertEqual((self.width("before"), self.width("after")), (130, 130))
        self.dialog.confirm_button.configure.assert_called_with(state="disabled")
        self.error.assert_called_once()

    def test_measurement_failure_never_leaves_a_confirmable_plan(self):
        with patch.object(self.dialog, "_fit_price_columns", side_effect=(None, tk.TclError("計測失敗"))):
            self.load(f"A,{MAX_INTEGER},設定\n")
        self.assertEqual(self.dialog.plan, ())
        self.assertEqual(self.dialog.tree.get_children(), ())
        self.dialog.confirm_button.configure.assert_called_with(state="disabled")
        self.error.assert_called_once()

    def test_non_price_columns_scrollbars_and_window_sizes_are_preserved(self):
        columns = tuple(self.dialog.tree["columns"])
        self.assertEqual(columns, ("code", "name", "before", "after", "operation", "change"))
        self.load(f"A,{MAX_INTEGER},設定\n")
        self.assertEqual([self.width(column) for column in ("code", "name", "operation", "change")],
                         [100, 170, 90, 80])
        self.assertEqual(tuple(self.dialog.tree.heading(column, "text") for column in columns),
                         ("商品コード", "商品名", "現在の販売単価", "更新後の販売単価", "処理", "変更"))
        self.assertEqual(str(self.scope["horizontal"].cget("orient")), "horizontal")
        self.assertTrue(self.dialog.tree.cget("xscrollcommand"))
        self.assertTrue(self.scope["horizontal"].cget("command"))
        self.set_price("A", MAX_INTEGER)
        self.load("A,,維持\n")
        fixed = sum(self.width(column) for column in columns if column != "name")
        minimum = fixed + int(self.dialog.tree.column("name", "minwidth"))
        self.assertGreater(minimum, 680 - 24 - self.scope["vertical"].winfo_reqwidth())
        constructor = ast.parse(textwrap.dedent(inspect.getsource(price_csv_gui.SalePriceCsvDialog.__init__)))
        sizes = {node.func.attr: tuple(argument.value for argument in node.args)
                 for node in ast.walk(constructor) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute) and node.func.attr in ("geometry", "minsize")}
        self.assertEqual(sizes, {"geometry": ("780x430",), "minsize": (680, 330)})


if __name__ == "__main__":
    unittest.main()
