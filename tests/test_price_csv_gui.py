"""Tkの画面を生成せず、実CSV・実DBと実際のGUIコールバックを検証する。"""

import ast
import inspect
from pathlib import Path
import sqlite3
import textwrap
from types import MethodType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app import InventoryApp
from inventory import CSV_COLUMNS, PRICED_CSV_COLUMNS, SALE_PRICE_UPDATE_COLUMNS, SalePriceUpdate
from price_csv_gui import SalePriceCsvDialog, preview_rows, preview_summary
from tests import test_price_csv as price_cases


class Value:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class PriceCsvGuiFlowTests(unittest.TestCase):
    snapshot = price_cases.PriceCsvTests.snapshot
    csv = price_cases.PriceCsvTests.csv
    plan = price_cases.PriceCsvTests.plan

    def setUp(self):
        price_cases.PriceCsvTests.setUp(self)
        product = self.store.get_product("A")
        self.app = SimpleNamespace(store=self.store, _sales_enabled=True, _procurement_enabled=True,
            _stock_operation_active=False, _price_csv_blocked=False, _csv_active=False,
            _loaded_product=product, _editing_code="A", _history_windows={}, backup_manager=None,
            _lifecycle_buttons=(), _movement_widgets=(), status_var=Value(),
            _set_shipment_controls=Mock(), _set_product_controls=Mock(), refresh_products=Mock(return_value=True),
            _show_success=Mock(), _show_error=Mock())
        for name, value in (("code_var", "A"), ("name_var", product.name), ("case_size_var", "6"),
                            ("reorder_point_var", "2"), ("master_price_var", "100"),
                            ("ship_quantity_var", ""), ("shipment_kind_var", ""),
                            ("shipment_price_var", ""), ("shipment_reason_var", "")):
            setattr(self.app, name, Value(value))
        for name in ("csv_import_button", "csv_template_button", "backup_button", "save_button",
                     "procurement_button", "price_csv_button"):
            setattr(self.app, name, Mock())
        for name in ("begin_stock_operation", "end_stock_operation", "_has_unsaved_price_csv_input",
                     "import_sale_prices_csv", "import_csv", "save_csv_template"):
            setattr(self.app, name, MethodType(getattr(InventoryApp, name), self.app))
        for target in ("app.messagebox.askyesno", "app.messagebox.showwarning", "app.show_stock_error",
                       "price_csv_gui.show_stock_error"):
            popup = patch(target, return_value=True)
            setattr(self, target.rsplit(".", 1)[1] + ("_dialog" if target.startswith("price_csv") else ""), popup.start())
            self.addCleanup(popup.stop)

    def dialog(self):
        dialog = object.__new__(SalePriceCsvDialog)
        dialog.master = self.app
        dialog.plan = ()
        dialog.confirmed_plan = None
        dialog._busy = False
        dialog.status_var = Value()
        dialog.tree = Mock()
        dialog.tree.get_children.return_value = ()
        dialog._fit_price_columns = Mock()
        for name in ("select_button", "template_button", "confirm_button", "close_button"):
            setattr(dialog, name, Mock())
        dialog.destroy = Mock()
        return dialog

    def test_success_updates_real_database_once_and_blocks_reentry(self):
        plan = self.plan()
        actual = self.store.update_sale_prices
        def save(preview):
            self.app.import_sale_prices_csv()
            return actual(preview)
        self.app._show_success.side_effect = lambda *_args: self.app.import_sale_prices_csv()
        with patch("app.choose_sale_price_update", return_value=plan) as choose, \
                patch.object(self.store, "update_sale_prices", side_effect=save) as update:
            self.app.import_sale_prices_csv()
        choose.assert_called_once_with(self.app)
        update.assert_called_once_with(plan)
        self.assertEqual(self.store.get_product("A").sale_unit_price_yen, 500)
        self.assertEqual(len(self.store.list_product_history("A").items), 2)
        self.assertFalse(self.app._stock_operation_active)
        self.assertFalse(self.app._csv_active)
        self.assertIn("1件", self.app._show_success.call_args.args[0])

    def test_cancel_never_writes_or_refreshes(self):
        before = self.snapshot()
        with patch("app.choose_sale_price_update", return_value=None):
            self.app.import_sale_prices_csv()
        self.assertEqual(self.snapshot(), before)
        self.app.refresh_products.assert_not_called()
        self.app._show_success.assert_not_called()
        self.assertFalse(self.app._stock_operation_active)

    def test_unsaved_master_and_shipment_input_are_not_discarded(self):
        for variable in (self.app.name_var, self.app.master_price_var, self.app.ship_quantity_var):
            old = variable.get()
            variable.set(old + "1")
            before = self.snapshot()
            with patch("app.choose_sale_price_update") as choose:
                self.app.import_sale_prices_csv()
            choose.assert_not_called()
            self.assertEqual(variable.get(), old + "1")
            self.assertEqual(self.snapshot(), before)
            variable.set(old)

    def test_new_blank_form_can_update_but_unsaved_new_product_cannot(self):
        self.app._loaded_product = None
        self.app._editing_code = None
        for name in ("code_var", "name_var", "case_size_var", "reorder_point_var", "master_price_var"):
            getattr(self.app, name).set("")
        self.assertFalse(self.app._has_unsaved_price_csv_input())
        self.app.code_var.set("NEW")
        with patch("app.choose_sale_price_update") as choose:
            self.app.import_sale_prices_csv()
        choose.assert_not_called()
        self.assertEqual(self.app.code_var.get(), "NEW")

    def test_conflict_is_not_success_and_does_not_overwrite_other_connection(self):
        plan = self.plan()
        self.store.update_product("A", "他画面の変更", 6, 2, sale_unit_price_yen=120)
        before = self.snapshot()
        with patch("app.choose_sale_price_update", return_value=plan):
            self.app.import_sale_prices_csv()
        self.assertEqual(self.snapshot(), before)
        self.app._show_success.assert_not_called()
        self.show_stock_error.assert_called_once()

    def test_committed_refresh_false_is_distinct_and_blocks_replay(self):
        self.app.refresh_products.return_value = False
        with patch("app.choose_sale_price_update", return_value=self.plan()) as choose:
            self.app.import_sale_prices_csv()
            self.app.import_sale_prices_csv()
        self.assertEqual(self.store.get_product("A").sale_unit_price_yen, 500)
        self.assertTrue(self.app._price_csv_blocked)
        choose.assert_called_once()
        self.assertIn("更新は完了", str(self.app._show_error.call_args.args[0]))
        self.app.price_csv_button.configure.assert_called_with(state="disabled")

    def test_committed_refresh_exception_is_distinct_and_blocks_replay(self):
        self.app.refresh_products.side_effect = OSError("表示取得失敗")
        with patch("app.choose_sale_price_update", return_value=self.plan()):
            self.app.import_sale_prices_csv()
        self.assertEqual(self.store.get_product("A").sale_unit_price_yen, 500)
        self.assertTrue(self.app._price_csv_blocked)
        self.assertIn("再更新せず", str(self.app._show_error.call_args.args[0]))

    def test_price_update_refreshes_product_history_and_preserves_stock_history_drafts(self):
        product_history = Mock()
        product_history.reload_after_stock_change.return_value = True
        stock_history = Mock()
        draft = Value("175")
        stock_history.reload_after_stock_change.side_effect = lambda: draft.set("")
        self.app._history_windows = {"product": product_history, "stock": stock_history}
        with patch("app.choose_sale_price_update", return_value=self.plan()):
            self.app.import_sale_prices_csv()
        product_history.reload_after_stock_change.assert_called_once()
        stock_history.reload_after_stock_change.assert_not_called()
        self.assertEqual(draft.get(), "175")
        self.app._show_success.assert_called_once()

    def test_committed_product_history_refresh_failure_blocks_replay(self):
        history = Mock()
        history.reload_after_stock_change.return_value = False
        self.app._history_windows = {"product": history}
        with patch("app.choose_sale_price_update", return_value=self.plan()):
            self.app.import_sale_prices_csv()
        self.assertEqual(self.store.get_product("A").sale_unit_price_yen, 500)
        self.assertTrue(self.app._price_csv_blocked)
        self.assertIn("更新は完了", str(self.app._show_error.call_args.args[0]))

    def test_lost_commit_response_blocks_unconditional_resend(self):
        actual = self.store.update_sale_prices
        def response_lost(plan):
            actual(plan)
            raise sqlite3.OperationalError("応答喪失")
        with patch("app.choose_sale_price_update", return_value=self.plan()) as choose, \
                patch.object(self.store, "update_sale_prices", side_effect=response_lost) as save:
            self.app.import_sale_prices_csv()
            self.app.import_sale_prices_csv()
        choose.assert_called_once()
        save.assert_called_once()
        self.assertTrue(self.app._price_csv_blocked)
        self.assertEqual(self.store.get_product("A").sale_unit_price_yen, 500)
        self.show_stock_error.assert_called_once()
        self.assertTrue(self.show_stock_error.call_args.kwargs["saving"])

    def test_disabled_old_schema_and_busy_controls_cannot_open_update(self):
        for flag in ("_stock_operation_active", "_price_csv_blocked"):
            setattr(self.app, flag, True)
            with patch("app.choose_sale_price_update") as choose:
                self.app.import_sale_prices_csv()
            choose.assert_not_called()
            setattr(self.app, flag, False)
        self.app._sales_enabled = False
        with patch("app.choose_sale_price_update") as choose:
            self.app.import_sale_prices_csv()
        choose.assert_not_called()

    def test_original_import_callback_accepts_six_columns_as_new_products_only(self):
        path = self.csv(PRICED_CSV_COLUMNS, "NEW,新商品,6,0,1,0\n")
        with patch("app.filedialog.askopenfilename", return_value=str(path)):
            self.app.import_csv()
        product = self.store.get_product("NEW")
        self.assertEqual((product.stock, product.sale_unit_price_yen), (1, 0))
        self.assertEqual(self.store.get_product("A").sale_unit_price_yen, 100)

    def test_product_template_default_stays_five_columns_and_six_is_selectable(self):
        for priced in (False, True):
            path = self.directory / f"new-template-{priced}.csv"
            def select(**options):
                self.assertEqual(options["typevariable"].get(), "従来5列CSV")
                self.assertEqual(len(options["filetypes"]), 2)
                if priced:
                    options["typevariable"].set("販売単価付き6列CSV")
                return str(path)
            with patch("app.tk.StringVar", side_effect=lambda *_args, **kwargs: Value(kwargs["value"])), \
                    patch("app.filedialog.asksaveasfilename", side_effect=select):
                self.app.save_csv_template()
            expected = PRICED_CSV_COLUMNS if priced else CSV_COLUMNS
            self.assertEqual(path.read_bytes(), (",".join(expected)+"\r\n").encode("utf-8-sig"))

    def test_update_dialog_loads_real_csv_and_renders_null_and_zero_without_writing(self):
        dialog = self.dialog()
        path = self.csv(SALE_PRICE_UPDATE_COLUMNS, "A,0,設定\nB,,未設定化\nC,,維持\n")
        before = self.snapshot()
        with patch("price_csv_gui.filedialog.askopenfilename", return_value=str(path)):
            dialog.select_csv()
        self.assertEqual(self.snapshot(), before)
        rows = preview_rows(dialog.plan)
        dialog._fit_price_columns.assert_any_call(rows)
        self.assertEqual(rows[0][2:4], ("100円", "0円"))
        self.assertEqual(rows[1][3], "未設定（NULL）")
        self.assertEqual(rows[2][2:4], ("未設定（NULL）", "未設定（NULL）"))
        self.assertEqual([call.kwargs["values"] for call in dialog.tree.insert.call_args_list], list(rows))
        self.assertIn("更新 2件", preview_summary(dialog.plan))
        self.assertIn("未設定化 1件", dialog.status_var.get())
        self.assertIn("変更なし 1件", dialog.status_var.get())

    def test_invalid_new_selection_clears_previous_plan_and_never_writes(self):
        dialog = self.dialog()
        dialog.plan = self.plan()
        path = self.csv(SALE_PRICE_UPDATE_COLUMNS, "MISSING,1,設定\n")
        before = self.snapshot()
        with patch("price_csv_gui.filedialog.askopenfilename", return_value=str(path)):
            dialog.select_csv()
        self.assertEqual(dialog.plan, ())
        self.assertEqual(self.snapshot(), before)
        dialog.confirm_button.configure.assert_called_with(state="disabled")
        self.show_stock_error_dialog.assert_called_once()

    def test_dialog_selection_and_confirmation_reentry_are_blocked(self):
        dialog = self.dialog()
        path = self.csv(SALE_PRICE_UPDATE_COLUMNS, "A,500,設定\n")
        def select(**_options):
            dialog.select_csv()
            return str(path)
        with patch("price_csv_gui.filedialog.askopenfilename", side_effect=select) as choose:
            dialog.select_csv()
        choose.assert_called_once()
        before = self.snapshot()
        plan = dialog.plan
        def confirm(*_args, **options):
            self.assertEqual(options["default"], "no")
            dialog.confirm()
            return True
        with patch("price_csv_gui.messagebox.askyesno", side_effect=confirm) as ask:
            dialog.confirm()
        ask.assert_called_once()
        self.assertIs(dialog.confirmed_plan, plan)
        dialog.destroy.assert_called_once()
        self.assertEqual(self.snapshot(), before)

    def test_dialog_no_or_closed_confirmation_preserves_the_database(self):
        for answer in (False, None):
            dialog = self.dialog()
            dialog.plan = self.plan()
            before = self.snapshot()
            with patch("price_csv_gui.messagebox.askyesno", return_value=answer) as ask:
                dialog.confirm()
            self.assertEqual(ask.call_args.kwargs["default"], "no")
            self.assertIsNone(dialog.confirmed_plan)
            dialog.destroy.assert_not_called()
            self.assertFalse(dialog._busy)
            self.assertEqual(self.snapshot(), before)

    def test_update_template_available_before_csv_selection_and_cancel_preserves_file(self):
        dialog = self.dialog()
        path = self.directory / "update-template.csv"
        before = self.snapshot()
        with patch("price_csv_gui.filedialog.asksaveasfilename", return_value=str(path)):
            dialog.save_template()
        self.assertEqual(path.read_bytes(), (",".join(SALE_PRICE_UPDATE_COLUMNS)+"\r\n").encode("utf-8-sig"))
        path.write_bytes(b"existing file")
        with patch("price_csv_gui.filedialog.asksaveasfilename", return_value=str(path)), \
                patch("price_csv_gui.messagebox.askyesno", return_value=False) as ask:
            dialog.save_template()
        self.assertEqual(path.read_bytes(), b"existing file")
        self.assertEqual(ask.call_args.kwargs["default"], "no")
        self.assertEqual(self.snapshot(), before)


class PriceCsvPlacementTests(unittest.TestCase):
    def test_price_csv_button_shares_existing_price_row_and_keeps_existing_positions(self):
        builder = ast.parse(textwrap.dedent(inspect.getsource(InventoryApp._build_widgets))).body[0]
        block = next(node for node in builder.body if isinstance(node, ast.If) and any(
            isinstance(child, ast.Attribute) and child.attr == "price_csv_button" for child in ast.walk(node)))
        widgets = []
        def widget(master, **options):
            value = SimpleNamespace(master=master, options=options, grid=Mock(), bind=Mock())
            widgets.append(value)
            return value
        editor = object()
        for sales in (False, True):
            widgets.clear()
            window = SimpleNamespace(_sales_enabled=sales, master_price_var=Value(), half_width_entries=[],
                                     import_sale_prices_csv=Mock())
            namespace = InventoryApp._build_widgets.__globals__.copy()
            namespace["ttk"] = SimpleNamespace(Frame=widget, Label=widget, Entry=widget, Button=widget)
            exec(compile(ast.Module(body=[block], type_ignores=[]), "price-row-configuration", "exec"),
                 namespace, {"self": window, "editor": editor})
            if not sales:
                self.assertEqual(widgets, [])
                continue
            row = window.master_price_entry.master
            row.grid.assert_called_once_with(row=3, column=0, columnspan=2, sticky="ew", pady=3)
            window.master_price_entry.grid.assert_called_once_with(row=0, column=1, padx=4)
            self.assertEqual(widgets[1].options["text"], "販売単価（税込円/個・任意）")
            self.assertIs(window.price_csv_button.master, row)
            self.assertEqual(window.price_csv_button.options["text"], "単価CSV更新")
            self.assertEqual(window.price_csv_button.options["width"], 0)
            window.price_csv_button.grid.assert_called_once_with(row=0, column=2, padx=(4, 0))
            self.assertIs(window.price_csv_button.options["command"], window.import_sale_prices_csv)
            self.assertEqual({call.args[0] for call in window.price_csv_button.bind.call_args_list},
                {"<Double-Button-1>", "<Return>", "<KeyRelease-Return>", "<KP_Enter>", "<KeyRelease-KP_Enter>"})
