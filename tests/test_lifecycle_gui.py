"""Actual existing Tk windows and fresh v4 DBs; native IME is simulated only."""

import ast
from contextlib import closing
import gc
import inspect
from pathlib import Path
import sqlite3
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app import InventoryApp
import backup
from history_view import product_details
from inventory import InitialProduct, InventoryStore
from receipts import ReceiptStore
from restore_backup import restore_database
from suppliers import SupplierStore
import schema
from tests.test_windows_ime import FakeIme


WORKSPACE = Path(__file__).resolve().parents[1]


class LifecycleLayoutConfigurationTests(unittest.TestCase):
    """Execute the actual size expressions without creating a Tcl/Tk window."""

    def configured_listing(self, version):
        builder = ast.parse(textwrap.dedent(inspect.getsource(InventoryApp._build_widgets))).body[0]
        start = next(index for index, node in enumerate(builder.body)
                     if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                     and node.targets[0].id == "listing")
        end = next(index for index, node in enumerate(builder.body)
                   if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                   and node.targets[0].id == "legend")

        def widget(master, **options):
            item = Mock()
            item.options = options
            return item

        window = SimpleNamespace(_lifecycle_enabled=version == 4, _sales_enabled=version in (3, 4),
                                 _on_select=Mock())
        namespace = InventoryApp._build_widgets.__globals__.copy()
        namespace["ttk"] = SimpleNamespace(Frame=widget, Treeview=widget, Scrollbar=widget)
        scope = {"self": window}
        exec(compile(ast.Module(body=[builder.body[0], *builder.body[start:end]], type_ignores=[]),
                     "app-listing-configuration", "exec"), namespace, scope)
        columns = {call.args[0]: call.kwargs for call in window.tree.column.call_args_list}
        headings = {call.args[0]: call.kwargs["text"] for call in window.tree.heading.call_args_list}
        return window.tree.options, columns, headings, scope["body"].options

    def test_v4_listing_keeps_all_existing_columns_and_adds_price_after_name(self):
        options, columns, headings, _ = self.configured_listing(4)
        self.assertEqual(options["columns"], ("code", "name", "sale_price", "case_size", "stock",
                                              "reorder_point", "state", "active"))
        self.assertEqual(tuple(key for key in options["columns"] if key != "sale_price"),
                         ("code", "name", "case_size", "stock", "reorder_point", "state", "active"))
        self.assertNotIn("displaycolumns", options)
        self.assertEqual(tuple(headings.values()), ("商品コード", "商品名", "販売単価（税込円/個）", "ケース入数（個）",
                                                   "在庫（個）", "発注点（個）", "状態", "有効／無効"))
        self.assertEqual([name for name, value in columns.items() if value["stretch"]], ["name"])
        self.assertEqual(columns["name"]["width"], 273)
        self.assertEqual(columns["name"]["minwidth"], 70)
        self.assertEqual(columns["active"]["width"], 70)
        self.assertTrue(all(value["minwidth"] == value["width"]
                            for name, value in columns.items() if name != "name"))
        self.assertEqual(columns["sale_price"]["anchor"], "e")
        self.assertEqual(options["height"], 6)

    def test_v4_initial_column_budget_reserves_scrollbar_and_border_space(self):
        _, columns, _, body = self.configured_listing(4)
        total = sum(value["width"] for value in columns.values())
        # This is a configuration budget, not a measurement of a Windows theme.
        for window_width in (960, 940):
            with self.subTest(window_width=window_width):
                self.assertLessEqual(total, window_width - 2 * body["padding"] - 29)

    def test_v1_v2_initial_column_widths_are_unchanged(self):
        expected = dict(zip(("code", "name", "case_size", "stock", "reorder_point", "state"),
                            (145, 290, 125, 105, 110, 100)))
        for version in (1, 2):
            with self.subTest(version=version):
                options, columns, _, _ = self.configured_listing(version)
                self.assertEqual(options["columns"], tuple(expected))
                self.assertEqual({name: value["width"] for name, value in columns.items()}, expected)

    def test_v3_adds_price_and_preserves_every_existing_heading_and_relative_order(self):
        options, columns, headings, _ = self.configured_listing(3)
        self.assertEqual(options["columns"], ("code", "name", "sale_price", "case_size", "stock",
                                              "reorder_point", "state"))
        self.assertEqual(tuple(key for key in options["columns"] if key != "sale_price"),
                         ("code", "name", "case_size", "stock", "reorder_point", "state"))
        self.assertEqual(tuple(text for key, text in headings.items() if key != "sale_price"),
                         ("商品コード", "商品名", "ケース入数（個）", "在庫（個）", "発注点（個）", "状態"))
        self.assertNotIn("displaycolumns", options)
        self.assertEqual(columns["name"]["width"], 290)
        self.assertEqual([key for key, value in columns.items() if value["stretch"]], ["name"])
        self.assertLessEqual(sum(value["width"] for value in columns.values()), 940 - 16 - 29)

    def configured_sizes(self, version):
        constructor = ast.parse(textwrap.dedent(inspect.getsource(InventoryApp.__init__))).body[0]
        window = SimpleNamespace(geometry=Mock(), minsize=Mock())
        scope = {"self": window, "version": version}
        for statement in constructor.body:
            flag = (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                    and isinstance(statement.targets[0], ast.Attribute)
                    and statement.targets[0].attr in (
                        "_lifecycle_enabled", "_procurement_enabled", "_sales_enabled"))
            size = (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
                    and isinstance(statement.value.func, ast.Attribute)
                    and isinstance(statement.value.func.value, ast.Name)
                    and statement.value.func.value.id == "self"
                    and statement.value.func.attr in ("geometry", "minsize"))
            if flag or size:
                code = compile(ast.Module(body=[statement], type_ignores=[]), "app-size-configuration", "exec")
                exec(code, InventoryApp.__init__.__globals__, scope)
        return window

    def test_v4_initial_size_matches_compact_v3(self):
        self.configured_sizes(4).geometry.assert_called_once_with("960x600")

    def test_v4_minimum_size_is_preserved(self):
        self.configured_sizes(4).minsize.assert_called_once_with(940, 560)

    def test_v1_v2_v3_size_branches_are_preserved(self):
        for version, geometry, minimum in ((1, "1060x730", (940, 690)),
                                           (2, "960x600", (940, 560)),
                                           (3, "960x600", (940, 560))):
            with self.subTest(version=version):
                window = self.configured_sizes(version)
                window.geometry.assert_called_once_with(geometry)
                window.minsize.assert_called_once_with(*minimum)

    def configured_save_row(self, *, lifecycle=True, sales=True):
        builder = ast.parse(textwrap.dedent(inspect.getsource(InventoryApp._build_widgets))).body[0]
        block = next(statement for statement in builder.body if isinstance(statement, ast.If)
                     and any(isinstance(node, ast.Attribute) and node.attr == "product_state_button"
                             for node in ast.walk(statement)))
        widgets = []

        def widget(master, **options):
            item = SimpleNamespace(master=master, options=options, grid=Mock(),
                                   columnconfigure=Mock(), bind=Mock())
            widgets.append(item)
            return item

        window = SimpleNamespace(_lifecycle_enabled=lifecycle, _sales_enabled=sales,
                                 toggle_product_active=Mock(), delete_product=Mock(), save_product=Mock())
        editor = object()
        namespace = InventoryApp.__init__.__globals__.copy()
        namespace["ttk"] = SimpleNamespace(Frame=widget, Label=widget, Button=widget)
        exec(compile(ast.Module(body=[block], type_ignores=[]), "app-save-row", "exec"),
             namespace, {"self": window, "editor": editor})
        return window, editor, widgets

    def test_v4_actions_use_two_buttons_in_the_existing_save_row_with_correct_commands(self):
        window, editor, widgets = self.configured_save_row()
        row = window.save_button.master
        self.assertIs(row.master, editor)
        row.grid.assert_called_once_with(row=4, column=0, columnspan=2, sticky="ew", pady=(3, 0))
        self.assertEqual(len(window._lifecycle_buttons), 2)
        self.assertIs(window._lifecycle_buttons[0], window.product_state_button)
        self.assertIs(window._lifecycle_buttons[1], window.delete_product_button)
        for button, command, text in ((window.product_state_button, window.toggle_product_active, "無効化"),
                                      (window.delete_product_button, window.delete_product, "完全削除"),
                                      (window.save_button, window.save_product, "登録する")):
            self.assertIs(button.master, row)
            self.assertIs(button.options["command"], command)
            self.assertEqual(button.options["text"], text)
            self.assertEqual(button.grid.call_args.kwargs["row"], 0)
        labels = [item for item in widgets if item.options.get("text") == "登録後の商品コードは変更できません。"]
        self.assertEqual(len(labels), 1)
        self.assertIs(labels[0].master, row)

    def test_legacy_save_and_guidance_positions_are_preserved(self):
        for sales in (False, True):
            with self.subTest(sales=sales):
                window, editor, widgets = self.configured_save_row(lifecycle=False, sales=sales)
                self.assertIs(window.save_button.master, editor)
                window.save_button.grid.assert_called_once_with(
                    row=4, column=1 if sales else 0, columnspan=1 if sales else 2, sticky="e", pady=(3, 0))
                widgets[0].grid.assert_called_once_with(
                    row=4 if sales else 3, column=0, columnspan=1 if sales else 2, sticky="w", pady=(3, 0))
                self.assertEqual(len(widgets), 2)

    def test_combined_state_action_routes_active_and_inactive_selection_without_a_window(self):
        for active, action in ((True, "deactivate"), (False, "reactivate"), (None, None)):
            with self.subTest(active=active):
                window = SimpleNamespace(_loaded_product=None if active is None else SimpleNamespace(is_active=active),
                                         _manage_product=Mock())
                InventoryApp.toggle_product_active(window)
                if action is None:
                    window._manage_product.assert_not_called()
                else:
                    window._manage_product.assert_called_once_with(action)

    def test_state_label_and_availability_follow_selection_busy_and_uncertain_states(self):
        for active, busy, blocked in ((True, False, False), (False, False, False), (None, False, False),
                                      (True, True, False), (False, True, False), (True, False, True)):
            with self.subTest(active=active, busy=busy, blocked=blocked):
                window = SimpleNamespace(_loaded_product=None if active is None else SimpleNamespace(is_active=active),
                                         _stock_operation_active=busy, _lifecycle_enabled=True,
                                         _lifecycle_blocked=blocked, _movement_widgets=(Mock(),),
                                         product_state_button=Mock(), delete_product_button=Mock())
                InventoryApp._set_product_controls(window)
                state = "normal" if active is not None and not busy and not blocked else "disabled"
                window.product_state_button.configure.assert_called_once_with(
                    text="再有効化" if active is False else "無効化", state=state)
                window.delete_product_button.configure.assert_called_once_with(state=state)
                if active is not True or busy:
                    window._movement_widgets[0].configure.assert_called_once_with(state="disabled")

    def test_unselected_product_management_cannot_start_a_write_or_confirmation(self):
        window = SimpleNamespace(_lifecycle_enabled=True, _editing_code=None, _lifecycle_blocked=False,
                                 begin_stock_operation=Mock(), store=Mock())
        for action in ("deactivate", "reactivate", "delete"):
            InventoryApp._manage_product(window, action)
        window.begin_stock_operation.assert_not_called()
        self.assertEqual(window.store.mock_calls, [])

    def test_management_buttons_keep_double_click_and_enter_guards(self):
        window, _, _ = self.configured_save_row()
        for name in ("ship_button", "adjust_button", "procurement_button", "backup_button",
                     "csv_import_button", "csv_template_button"):
            setattr(window, name, SimpleNamespace(bind=Mock()))
        builder = ast.parse(textwrap.dedent(inspect.getsource(InventoryApp._build_widgets))).body[0]
        bindings = next(statement for statement in builder.body if isinstance(statement, ast.For)
                        and any(isinstance(node, ast.Starred) and isinstance(node.value, ast.Attribute)
                                and node.value.attr == "_lifecycle_buttons" for node in ast.walk(statement.iter)))
        exec(compile(ast.Module(body=[bindings], type_ignores=[]), "app-enter-guards", "exec"),
             InventoryApp.__init__.__globals__, {"self": window, "receipt_widgets": ()})
        expected = {"<Double-Button-1>", "<Return>", "<KeyRelease-Return>", "<KP_Enter>", "<KeyRelease-KP_Enter>"}
        for button in window._lifecycle_buttons:
            self.assertEqual({call.args[0] for call in button.bind.call_args_list}, expected)
            for call in button.bind.call_args_list:
                self.assertEqual(call.args[1](None), "break")


class LifecycleGuiTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gc.collect)
        directory = tempfile.TemporaryDirectory(prefix=".test-lifecycle-gui-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "fresh-v4.sqlite3"
        schema.create_v4_database(self.path)
        self.store = InventoryStore(self.path)
        self.addCleanup(self.store.close)
        self.store.add_product("A", "在庫商品", 6, 2, sale_unit_price_yen=100)
        self.store.add_product("B", "空商品", 6, 2)
        self.store.receive("A", bottles=10)
        self.store.import_products((InitialProduct(2, "O", "初期商品", 6, 0, 5),
                                    InitialProduct(3, "Z", "ゼロ初期商品", 6, 0, 0)))
        for name in ("askyesno", "showerror", "showinfo"):
            popup = patch(f"tkinter.messagebox.{name}", return_value=True)
            setattr(self, name, popup.start())
            self.addCleanup(popup.stop)
            self.addCleanup(getattr(self, name).reset_mock, return_value=True, side_effect=True)
        self.app = InventoryApp(self.store, db_kind="test")
        self.addCleanup(self.close_app)
        self.app.ime_input.backend = FakeIme()
        self.callbacks = []
        self.app.report_callback_exception = lambda *args: self.callbacks.append(args)
        self.app.withdraw()
        self.select_product("A")

    def tearDown(self):
        self.assertEqual(self.callbacks, [])

    def close_app(self):
        if self.app is not None:
            self.app.destroy()
            self.app = None

    def pump(self):
        self.app.update_idletasks()
        self.app.update()

    def snapshot(self):
        return tuple(self.store._connection.iterdump())

    def select_product(self, code):
        self.assertTrue(self.app.refresh_products(preferred_code=code))
        self.pump()

    def include_inactive(self):
        if not self.app.include_inactive_var.get():
            self.app.include_inactive_check.invoke()
            self.pump()

    def history(self, identifier=None):
        window = self.app.open_history("stock")
        window.refresh()
        if identifier is not None:
            window.tree.selection_set(str(identifier))
        self.pump()
        return window

    def latest(self, kind, code="A"):
        return self.store.list_stock_history(product_code=code, kind=kind).items[0].id

    def cancel_in_gui(self, identifier):
        window = self.history(identifier)
        self.assertFalse(window.cancel_button.instate(["disabled"]), window.cancel_status_var.get())
        window.cancel_button.invoke()
        self.pump()
        self.assertEqual(window.tree.set(str(identifier), "cancelled"), "取消済み")
        self.assertIn("cancelled_original", window.tree.item(str(identifier), "tags"))
        schema.validate_lifecycle_history(self.store._connection)
        return window

    def test_zero_stock_deactivation_default_filter_and_search_checkbox(self):
        self.select_product("B")
        self.app.product_state_button.invoke()
        self.pump()
        self.assertFalse(self.store.get_product("B").is_active)
        self.assertNotIn("B", self.app.tree.get_children())
        self.assertIsNone(self.app._editing_code)
        self.app.search_var.set("空商品")
        self.assertEqual(self.app.tree.get_children(), ())
        self.include_inactive()
        self.assertEqual(self.app.tree.get_children(), ("B",))
        self.assertEqual(self.app.tree.set("B", "active"), "無効")
        self.assertEqual(self.app.tree.set("B", "state"), "要発注")
        self.assertEqual(self.store.get_product("B").stock, 0)

    def test_positive_stock_deactivation_preserves_stock_and_audits_once(self):
        before = self.snapshot()
        ledger = self.store.list_stock_history().items
        count = len(self.store.list_product_history("A").items)
        self.app.product_state_button.invoke()
        self.pump()
        self.assertEqual(self.store.get_product("A").stock, 10)
        self.assertFalse(self.store.get_product("A").is_active)
        self.assertEqual(self.store.list_stock_history().items, ledger)
        self.assertEqual(len(self.store.list_product_history("A").items), count + 1)
        self.assertNotEqual(self.snapshot(), before)
        self.include_inactive()
        self.select_product("A")
        self.assertIn("無効", self.app.selected_var.get())
        self.assertEqual(self.app.product_state_button.cget("text"), "再有効化")
        self.assertFalse(self.app.product_state_button.instate(["disabled"]))
        self.assertTrue(self.app.ship_button.instate(["disabled"]))
        self.assertTrue(self.app.adjust_button.instate(["disabled"]))
        details = dict(product_details(self.store.list_product_history("A").items[0]))
        self.assertEqual(details["変更後の有効状態"], "無効")

    def test_reactivate_button_restores_regular_receipt_shipment_adjustment(self):
        self.app.product_state_button.invoke()
        self.include_inactive()
        self.select_product("A")
        self.app.product_state_button.invoke()
        self.pump()
        self.assertTrue(self.store.get_product("A").is_active)
        self.assertEqual(self.app.tree.set("A", "active"), "有効")
        self.assertEqual(self.app.product_state_button.cget("text"), "無効化")
        self.assertFalse(self.app.ship_button.instate(["disabled"]))
        self.assertFalse(self.app.adjust_button.instate(["disabled"]))
        procurement = self.app.open_procurement()
        procurement.receipt_units_var.set("2")
        procurement.receipt_button.invoke()
        self.pump()
        self.assertEqual(self.store.get_product("A").stock, 12)
        self.app.shipment_kind_var.set("販売")
        self.app.ship_quantity_var.set("1")
        self.app.ship_button.invoke()
        self.pump()
        self.assertEqual(self.store.get_product("A").stock, 11)
        adjustment = self.app.open_adjustment()
        adjustment.quantity_var.set("-1")
        adjustment.reason_var.set("その他")
        adjustment.reason_text_var.set("棚卸確認")
        adjustment.save_button.invoke()
        self.pump()
        self.assertEqual(self.store.get_product("A").stock, 10)
        self.showerror.assert_not_called()
        schema.validate_lifecycle_history(self.store._connection)

    def test_inactive_procurement_disables_new_receipt_and_api_rejects_stale_call(self):
        self.store.deactivate_product("A")
        self.include_inactive()
        self.select_product("A")
        window = self.app.open_procurement()
        self.assertIsNotNone(window)
        self.assertTrue(window.receipt_button.instate(["disabled"]))
        self.assertIn("無効", window.receipt_product_var.get())
        before = self.snapshot()
        window.receipt_units_var.set("1")
        window.receive_stock()
        self.assertEqual(self.snapshot(), before)
        self.assertIn("無効", self.showerror.call_args.args[1])

    def test_state_change_closes_stale_stock_windows_and_refreshes_product_history(self):
        adjustment = self.app.open_adjustment()
        procurement = self.app.open_procurement()
        history = self.app.open_history("product")
        history.tree.selection_set(history.tree.get_children()[0])
        history.open_detail()
        detail = history.detail_window
        self.app.product_state_button.invoke()
        self.pump()
        self.assertFalse(adjustment.winfo_exists())
        self.assertFalse(procurement.winfo_exists())
        self.assertFalse(detail.winfo_exists())
        revision = self.store.list_product_history("A").items[0]
        self.assertEqual(history.tree.set(str(revision.id), "operation"), "無効化")

    def test_inactive_receipt_and_adjustment_cancellations_are_available(self):
        self.store.adjust_stock("A", 2, "OTHER")
        adjustment = self.latest("adjustment")
        self.store.deactivate_product("A")
        self.cancel_in_gui(adjustment)
        self.assertEqual(self.store.get_product("A").stock, 10)
        self.cancel_in_gui(self.latest("receipt"))
        self.assertEqual(self.store.get_product("A").stock, 0)
        self.assertFalse(self.store.get_product("A").is_active)

    def test_positive_and_negative_adjustment_cancellation_buttons(self):
        for quantity in (3, -4):
            self.store.adjust_stock("A", quantity, "OTHER")
            identifier = self.latest("adjustment")
            window = self.cancel_in_gui(identifier)
            self.assertEqual(self.store.get_product("A").stock, 10)
            self.assertEqual(self.askyesno.call_args.args[0], "在庫調整取消")
            window.tree.selection_set(str(identifier))
            self.pump()
            self.assertTrue(window.cancel_button.instate(["disabled"]))
            count = len(self.store.list_stock_history().items)
            window.cancel_button.invoke()
            self.assertEqual(len(self.store.list_stock_history().items), count)

    def test_opening_cancellation_button_including_zero_and_inactive(self):
        for code, quantity in (("O", 5), ("Z", 0)):
            self.store.deactivate_product(code)
            identifier = self.latest("opening", code)
            self.cancel_in_gui(identifier)
            self.assertEqual(self.store.get_product(code).stock, 0)
            self.assertEqual(self.askyesno.call_args.args[0], "初期在庫取消")
            if quantity == 0:
                self.assertIn("在庫は変わりません", self.askyesno.call_args.args[1])
            undo = self.store.list_stock_history(product_code=code, kind="reversal").items[0]
            self.assertEqual((undo.quantity_delta, undo.reversal_of_id), (-quantity, identifier))

    def test_opening_button_requires_every_later_receipt_shipment_and_adjustment_cancelled(self):
        self.store.receive("O", bottles=1)
        receipt = self.latest("receipt", "O")
        self.store.ship("O", 1, shipment_kind="OTHER")
        shipment = self.latest("shipment", "O")
        self.store.adjust_stock("O", 1, "OTHER")
        adjustment = self.latest("adjustment", "O")
        opening = self.latest("opening", "O")
        for identifier in (receipt, shipment, adjustment):
            window = self.history(opening)
            self.assertTrue(window.cancel_button.instate(["disabled"]))
            self.assertIn("未取消", window.cancel_status_var.get())
            self.cancel_in_gui(identifier)
        self.cancel_in_gui(opening)
        self.assertEqual(self.store.get_product("O").stock, 0)

    def test_delete_without_movements_clears_selection_fields_and_history_detail_then_reuses_code(self):
        self.select_product("B")
        history = self.app.open_history("product")
        history.code_var.set("B")
        history.search()
        history.tree.selection_set(history.tree.get_children()[0])
        history.open_detail()
        detail = history.detail_window
        self.app.delete_product_button.invoke()
        self.pump()
        self.assertNotIn("B", self.app.tree.get_children())
        self.assertIsNone(self.app._editing_code)
        self.assertIsNone(self.app._loaded_product)
        self.assertEqual(self.app.tree.selection(), ())
        self.assertEqual(self.app.code_var.get(), "")
        self.assertEqual(self.app.name_var.get(), "")
        self.assertEqual(self.app.ship_quantity_var.get(), "")
        self.assertEqual(history.tree.get_children(), ())
        self.assertFalse(detail.winfo_exists())
        self.app.code_var.set("B")
        self.app.name_var.set("再登録")
        self.app.case_size_var.set("1")
        self.app.reorder_point_var.set("0")
        self.app.save_button.invoke()
        self.pump()
        self.assertEqual(self.store.get_product("B").name, "再登録")

    def test_delete_confirmation_names_code_product_history_and_defaults_to_no(self):
        self.select_product("B")
        before = self.snapshot()
        self.askyesno.return_value = False
        self.app.delete_product_button.invoke()
        self.assertEqual(self.snapshot(), before)
        call = self.askyesno.call_args
        self.assertEqual(call.kwargs["default"], "no")
        for text in ("B", "空商品", "履歴", "元に戻せません"):
            self.assertIn(text, call.args[1])
        self.assertEqual(self.app._editing_code, "B")
        self.showinfo.assert_not_called()

    def test_no_or_closed_state_confirmation_has_no_effect(self):
        for response in (False, None):
            self.askyesno.return_value = response
            before = self.snapshot()
            self.app.product_state_button.invoke()
            self.assertEqual(self.snapshot(), before)
            self.assertFalse(self.app._stock_operation_active)

    def test_delete_rejection_explains_positive_stock_and_uncancelled_zero_opening(self):
        for code, reason in (("A", "在庫が残"), ("Z", "未取消")):
            self.select_product(code)
            before = self.snapshot()
            self.app.delete_product_button.invoke()
            self.assertEqual(self.snapshot(), before)
            self.assertIn(reason, self.showerror.call_args.args[1])
        self.askyesno.assert_not_called()

    def test_delete_formally_cancelled_opening_updates_open_stock_window(self):
        opening = self.latest("opening", "O")
        history = self.cancel_in_gui(opening)
        self.select_product("O")
        self.app.delete_product_button.invoke()
        self.pump()
        self.assertNotIn("O", self.app.tree.get_children())
        self.assertEqual(self.store.list_stock_history(product_code="O").items, ())
        self.assertFalse(any(history.tree.set(item, "code") == "O" for item in history.tree.get_children()))

    def test_delete_all_cancelled_versions_through_gui_preserves_other_products_and_supplier(self):
        with closing(SupplierStore(self.path)) as suppliers, closing(ReceiptStore(self.path)) as receipts:
            supplier = suppliers.add_supplier("共通仕入先")
            receipts.receive("O", bottles=3, supplier_id=supplier.id, purchase_total_yen=100)
            receipt = self.latest("receipt", "O")
            receipts.revise_procurement(receipt, expected_revision_no=0, purchase_total_yen=120, reason="訂正")
            receipts.receive("B", bottles=1, supplier_id=supplier.id)
        self.store.ship("O", 2, shipment_kind="SALE", sale_unit_price_yen=100)
        shipment = self.latest("shipment", "O")
        self.store.confirm_sale_price(shipment, expected_revision_no=0, sale_unit_price_yen=150)
        self.store.adjust_stock("O", -1, "OTHER")
        for identifier in (self.latest("adjustment", "O"), shipment, receipt, self.latest("opening", "O")):
            self.cancel_in_gui(identifier)
        connection = self.store._connection
        tables = ("products", "product_revisions", "stock_movements", "receipt_procurement_revisions",
                  "shipment_revisions", "suppliers", "sqlite_sequence")
        before = {table: [tuple(row) for row in connection.execute(f'SELECT * FROM {table} ORDER BY 1,2')]
                  for table in tables}
        movement_ids = {row[0] for row in before["stock_movements"] if row[1] == "O"}
        self.select_product("O")
        self.app.delete_product_button.invoke()
        self.pump()
        for table in tables:
            key = 0 if table in ("products", "receipt_procurement_revisions", "shipment_revisions") else 1
            expected = before[table] if table in ("suppliers", "sqlite_sequence") else [
                row for row in before[table] if (row[0] not in movement_ids if table in (
                    "receipt_procurement_revisions", "shipment_revisions") else row[key] != "O")]
            self.assertEqual([tuple(row) for row in connection.execute(f'SELECT * FROM {table} ORDER BY 1,2')], expected, table)
        self.showerror.assert_not_called()
        schema.validate_lifecycle_history(connection)

    def test_adjustment_cancellation_rechecks_stock_during_confirmation(self):
        self.store.adjust_stock("B", 2, "OTHER")
        identifier = self.latest("adjustment", "B")
        window = self.history(identifier)
        def ship_elsewhere(*args, **kwargs):
            with closing(InventoryStore(self.path)) as other:
                other.ship("B", 2, shipment_kind="OTHER")
            return True
        self.askyesno.side_effect = ship_elsewhere
        window.cancel_button.invoke()
        self.assertEqual(self.store.get_product("B").stock, 0)
        self.assertEqual(self.store.list_stock_history(product_code="B", kind="reversal").items, ())
        self.assertIn("在庫調整取消", self.showerror.call_args.args[1])

    def test_opening_cancellation_rechecks_pending_history_during_confirmation(self):
        identifier = self.latest("opening", "O")
        window = self.history(identifier)
        def receive_elsewhere(*args, **kwargs):
            with closing(InventoryStore(self.path)) as other:
                other.receive("O", bottles=1)
            return True
        self.askyesno.side_effect = receive_elsewhere
        window.cancel_button.invoke()
        self.assertEqual(self.store.get_product("O").stock, 6)
        self.assertEqual(self.store.list_stock_history(product_code="O", kind="reversal").items, ())
        self.assertIn("未取消", self.showerror.call_args.args[1])

    def test_delete_refreshes_global_procurement_history_open_for_another_product(self):
        self.store.receive("O", bottles=1)
        receipt = self.latest("receipt", "O")
        self.store.cancel_receipt(receipt)
        self.store.cancel_opening(self.latest("opening", "O"))
        window = self.app.open_procurement()
        window.load_history()
        self.assertTrue(window.history_tree.exists(str(receipt)))
        self.select_product("O")
        self.app.delete_product_button.invoke()
        self.pump()
        self.assertTrue(window.winfo_exists())
        self.assertFalse(window.history_tree.exists(str(receipt)))
        self.assertIsNone(window._revision)
        self.assertEqual(self.store.get_product("A").stock, 10)

    def test_delete_confirmation_rechecks_concurrent_stock_and_recreation(self):
        self.select_product("B")
        def change(*args, **kwargs):
            with closing(InventoryStore(self.path)) as other:
                other.receive("B", bottles=1)
            return True
        self.askyesno.side_effect = change
        self.app.delete_product_button.invoke()
        self.assertEqual(self.store.get_product("B").stock, 1)
        self.assertIn("変更", self.showerror.call_args.args[1])
        self.showinfo.assert_not_called()

    def test_state_confirmation_rechecks_concurrent_change(self):
        def change(*args, **kwargs):
            with closing(InventoryStore(self.path)) as other:
                other.update_product("A", "別名", 6, 2)
            return True
        self.askyesno.side_effect = change
        self.app.product_state_button.invoke()
        self.assertTrue(self.store.get_product("A").is_active)
        self.assertIn("変更", self.showerror.call_args.args[1])

    def test_lifecycle_confirmation_blocks_reentrant_actions(self):
        def reenter(*args, **kwargs):
            self.app.deactivate_product()
            self.app.delete_product()
            self.assertTrue(self.app.product_state_button.instate(["disabled"]))
            self.assertTrue(self.app.delete_product_button.instate(["disabled"]))
            return True
        self.askyesno.side_effect = reenter
        count = len(self.store.list_product_history("A").items)
        self.app.product_state_button.invoke()
        self.assertEqual(self.askyesno.call_count, 1)
        self.assertEqual(len(self.store.list_product_history("A").items), count + 1)

    def test_delete_failure_rolls_back_and_keeps_gui_selection(self):
        self.select_product("B")
        self.store._connection.execute("CREATE TEMP TRIGGER fail_gui_delete BEFORE DELETE ON product_revisions "
                                       "BEGIN SELECT RAISE(ABORT,'injected GUI deletion failure'); END")
        before = self.snapshot()
        self.app.delete_product_button.invoke()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.app._editing_code, "B")
        self.assertIn("B", self.app.tree.get_children())
        self.showinfo.assert_not_called()

    def test_unknown_commit_response_cannot_replay_lifecycle_operations(self):
        operation = self.store.deactivate_product
        def uncertain(*args, **kwargs):
            operation(*args, **kwargs)
            raise sqlite3.OperationalError("response lost")
        with patch.object(self.store, "deactivate_product", side_effect=uncertain) as saved:
            self.app.product_state_button.invoke()
            self.app.deactivate_product()
            self.assertEqual(saved.call_count, 1)
        self.assertFalse(self.store.get_product("A").is_active)
        self.assertTrue(self.app._lifecycle_blocked)
        self.assertTrue(self.app.delete_product_button.instate(["disabled"]))

    def test_sale_confirmation_summary_and_shipment_filter_on_v4_gui(self):
        self.app.shipment_kind_var.set("販売")
        self.app.ship_quantity_var.set("2")
        self.app.ship_button.invoke()
        self.pump()
        shipment = self.latest("shipment")
        window = self.history(shipment)
        window.confirm_price_var.set("150")
        window.confirm_price_button.invoke()
        self.pump()
        self.assertEqual(self.store.sales_summary()["total_yen"], 300)
        self.assertEqual(self.store.get_product("A").stock, 8)
        window.kind_var.set("出荷")
        window.shipment_kind_var.set("販売")
        window.search_button.invoke()
        self.assertEqual(window.tree.get_children(), (str(shipment),))
        self.cancel_in_gui(shipment)
        self.assertEqual(self.store.sales_summary()["total_yen"], 0)

    def test_procurement_revision_gui_preserves_v4_stock(self):
        window = self.app.open_procurement()
        window.receipt_units_var.set("1")
        window.receipt_total_var.set("10")
        window.receipt_button.invoke()
        self.pump()
        receipt = self.latest("receipt")
        window.load_history()
        window.history_tree.selection_set(str(receipt))
        window._history_selected()
        window.revision_total_var.set("20")
        window.revision_reason_var.set("伝票訂正")
        window.revision_button.invoke()
        self.pump()
        with closing(ReceiptStore(self.path)) as receipts:
            self.assertEqual(receipts._get_procurement(receipt).purchase_total_yen, 20)
        self.assertEqual(self.store.get_product("A").stock, 11)

    def test_new_buttons_enter_is_isolated_and_numeric_ime_registration_is_preserved(self):
        self.app.deiconify()
        self.pump()
        before = self.snapshot()
        for button in self.app._lifecycle_buttons:
            button.focus_force()
            self.pump()
            button.event_generate("<Return>")
            button.event_generate("<KeyRelease-Return>")
            self.pump()
        self.assertEqual(self.snapshot(), before)
        self.askyesno.assert_not_called()
        window = self.app.open_adjustment()
        self.assertIn(window.quantity_entry, self.app.ime_input.entries)

    def test_csv_button_imports_active_product_with_exact_opening_stock_on_v4(self):
        path = self.path.parent / "fresh-input.csv"
        path.write_text("商品コード,商品名,ケース入数,発注点,初期在庫数\nCSV4,CSV商品,6,0,4\n", encoding="utf-8-sig")
        with patch("app.filedialog.askopenfilename", return_value=str(path)):
            self.app.csv_import_button.invoke()
        self.pump()
        product = self.store.get_product("CSV4")
        self.assertEqual(product.stock, 4)
        self.assertTrue(product.is_active)
        self.assertIn("CSV4", self.app.tree.get_children())
        history = self.store.list_stock_history(product_code="CSV4").items
        self.assertEqual([(row.kind, row.quantity_delta) for row in history], [("opening", 4)])
        self.showerror.assert_not_called()

    def test_manual_backup_button_and_restore_keep_v4_state_and_history(self):
        self.store.deactivate_product("A")
        manager = backup.BackupManager(self.path, backup_root=self.path.parent / "new-backups",
                                       state_root=self.path.parent / "new-state")
        self.app.backup_manager = manager
        self.app.end_stock_operation()
        expected = backup.validate_database(self.path)
        self.app.backup_button.invoke()
        self.pump()
        copies = list(manager.directory.glob("*.sqlite3"))
        self.assertEqual(len(copies), 1)
        self.assertEqual(backup.validate_database(copies[0]), expected)
        restored = self.path.parent / "fresh-restored.sqlite3"
        restore_database(copies[0], restored)
        self.assertEqual(backup.validate_database(restored), expected)
        self.showerror.assert_not_called()

    def test_old_version_gui_has_original_columns_and_no_lifecycle_controls(self):
        root = Path(self.path).parent
        for version in (1, 2, 3):
            path = root / f"old-v{version}.sqlite3"
            if version > 1:
                getattr(schema, f"create_v{version}_database")(path)
            with closing(InventoryStore(path)) as store:
                app = InventoryApp(store, db_kind="test")
                try:
                    app.withdraw()
                    self.assertFalse(app._lifecycle_enabled)
                    self.assertFalse(hasattr(app, "deactivate_button"))
                    self.assertFalse(hasattr(app, "reactivate_button"))
                    self.assertFalse(hasattr(app, "product_state_button"))
                    expected = ("code", "name") + (("sale_price",) if version == 3 else ())
                    self.assertEqual(tuple(app.tree["columns"]), expected + ("case_size", "stock", "reorder_point", "state"))
                finally:
                    app.destroy()

    def test_v4_starts_at_compact_geometry_without_reducing_tree_rows(self):
        self.app.deiconify()
        self.pump()
        self.assertEqual((self.app.winfo_width(), self.app.winfo_height()), (960, 600))
        self.assertEqual(self.app.minsize(), (940, 560))
        self.assertEqual(int(self.app.tree.cget("height")), 6)
        self.assertEqual(self.app.tree.master.master.grid_rowconfigure(2)["weight"], 1)

    def assert_listing_columns_and_text_fit(self):
        from tkinter import font, ttk

        tree = self.app.tree
        columns = tuple(tree["columns"])
        self.assertEqual(columns, ("code", "name", "sale_price", "case_size", "stock", "reorder_point", "state", "active"))
        self.assertTrue(tree.winfo_ismapped())
        row = tree.get_children()[0]
        boxes = [tree.bbox(row, column) for column in columns]
        self.assertTrue(all(boxes))
        row_y = boxes[0][1] + boxes[0][3] // 2
        visible_pixels = [x for x in range(tree.winfo_width()) if tree.identify_region(x, row_y) == "cell"]
        self.assertTrue(visible_pixels)
        left, right = visible_pixels[0], visible_pixels[-1] + 1
        self.assertEqual(len(visible_pixels), right - left)
        self.assertEqual(tree.xview(), (0.0, 1.0), "一覧内部に画面外の列があります")
        listing = tree.master
        scrollbar = listing.grid_slaves(row=0, column=1)[0]
        outer_padding = self.app.winfo_width() - listing.winfo_width()
        tree_insets = tree.winfo_width() - (right - left)
        available = self.app.winfo_width() - outer_padding - scrollbar.winfo_width() - tree_insets
        self.assertGreaterEqual(outer_padding, 16)
        self.assertGreater(scrollbar.winfo_width(), 0)
        self.assertEqual(listing.winfo_width(), tree.winfo_width() + scrollbar.winfo_width())
        self.assertLessEqual(sum(int(tree.column(column, "width")) for column in columns), available)
        self.assertLessEqual(boxes[-1][0] + boxes[-1][2], right, "有効／無効列の右端が欠けています")
        self.assertLessEqual(tree.winfo_width() - right, left + 1, "一覧右端に余計な空白があります")
        self.assertGreaterEqual(int(tree.column("name", "width")), 273)
        self.assertEqual(int(tree.column("active", "width")), 70)

        style = ttk.Style(self.app)
        heading_font = font.Font(root=self.app, font=style.lookup("Treeview.Heading", "font"))
        cell_font = font.Font(root=self.app, font=style.lookup("Treeview", "font"))
        padding = tuple(self.app.winfo_pixels(str(value)) for value in
                        self.app.tk.splitlist(style.lookup("Treeview.Heading", "padding") or "0"))
        horizontal_padding = (2 * padding[0] if len(padding) < 3 else padding[0] + padding[2])
        border = self.app.winfo_pixels(str(style.lookup("Treeview.Heading", "borderwidth") or 0))
        heading_insets = max(8, horizontal_padding + 2 * border)
        samples = {"code": ("WWWWWW", "000001"), "name": ("商品名表示確認",),
                   "sale_price": ("未設定", "0円", "1,280円", "10,000円", "9,223,372,036,854,775,807円"),
                   "case_size": ("999999",), "stock": ("999999",), "reorder_point": ("999999",),
                   "state": ("要発注",), "active": ("有効", "無効")}
        for column in columns:
            with self.subTest(column=column):
                width = int(tree.column(column, "width"))
                self.assertLessEqual(heading_font.measure(tree.heading(column, "text")) + heading_insets, width)
                for text in samples[column]:
                    self.assertLessEqual(cell_font.measure(text) + 8, width)

    def test_v4_first_display_at_960_keeps_the_last_column_and_text_visible(self):
        self.app.deiconify()
        self.pump()
        self.assertEqual((self.app.winfo_width(), self.app.winfo_height()), (960, 600))
        self.assert_listing_columns_and_text_fit()

    def test_v4_first_display_at_940_keeps_the_last_column_and_text_visible(self):
        self.app.geometry("940x560")
        self.app.deiconify()
        self.pump()
        self.assertEqual((self.app.winfo_width(), self.app.winfo_height()), (940, 560))
        self.assert_listing_columns_and_text_fit()

    def test_v4_search_selection_and_inactive_toggle_keep_all_columns_visible(self):
        self.store.deactivate_product("B")
        self.app.deiconify()
        self.app.search_var.set("空商品")
        self.assertEqual(self.app.tree.get_children(), ())
        self.include_inactive()
        self.select_product("B")
        self.assertEqual(self.app.tree.selection(), ("B",))
        self.assertEqual(self.app.tree.set("B", "active"), "無効")
        self.assertEqual(self.app.tree.set("B", "state"), "要発注")
        self.assert_listing_columns_and_text_fit()
        self.app.include_inactive_check.invoke()
        self.pump()
        self.assertEqual(self.app.tree.get_children(), ())
        self.assertIsNone(self.app._editing_code)
        self.app.search_var.set("")
        self.select_product("A")
        self.assertEqual(self.app.tree.selection(), ("A",))
        self.assertEqual(self.app.tree.set("A", "active"), "有効")
        self.assert_listing_columns_and_text_fit()

    def test_management_actions_share_existing_save_row_without_an_extra_editor_row(self):
        editor = self.app.master_price_entry.master.master
        actions = self.app.product_state_button.master
        self.assertIs(self.app.delete_product_button.master, actions)
        self.assertIs(self.app.save_button.master, actions)
        self.assertIs(actions.master, editor)
        self.assertEqual((actions.grid_info()["row"], actions.grid_info()["columnspan"]), (4, 2))
        self.assertEqual({child.grid_info()["row"] for child in editor.grid_slaves()}, {0, 1, 2, 3, 4})
        self.assertEqual({button.grid_info()["row"] for button in (
            self.app.product_state_button, self.app.delete_product_button, self.app.save_button)}, {0})
        self.assertEqual(editor.grid_info()["column"], 0)
        movement = self.app.ship_button.master.master
        self.assertEqual(movement.grid_info()["column"], 1)
        self.assertIs(editor.master, movement.master)
        self.assertEqual(editor.master.grid_info()["row"], 4)

    def test_compact_sizes_keep_visible_home_controls_inside_and_nonoverlapping_in_all_states(self):
        from tkinter import ttk
        self.store.deactivate_product("B")
        self.app.include_inactive_var.set(True)
        self.app.deiconify()

        def leaves(parent):
            for child in parent.winfo_children():
                if child.winfo_ismapped():
                    if isinstance(child, (ttk.Label, ttk.Button, ttk.Entry, ttk.Combobox,
                                          ttk.Checkbutton, ttk.Treeview, ttk.Scrollbar)):
                        yield child
                    yield from leaves(child)

        for width, height in ((960, 600), (940, 560)):
            self.app.geometry(f"{width}x{height}")
            for state in ("active", "inactive", "unselected", "new"):
                with self.subTest(size=(width, height), state=state):
                    if state in ("active", "inactive"):
                        self.select_product("A" if state == "active" else "B")
                        self.app.shipment_kind_var.set("販売")
                    elif state == "unselected":
                        self.app.tree.selection_remove(self.app.tree.selection())
                        self.app._on_select()
                    else:
                        self.app.new_product()
                    self.pump()
                    self.assertEqual((self.app.winfo_width(), self.app.winfo_height()), (width, height))
                    self.assert_listing_columns_and_text_fit()
                    widgets = list(leaves(self.app))
                    origin = (self.app.winfo_rootx(), self.app.winfo_rooty())
                    rectangles = []
                    for widget in widgets:
                        left, top = widget.winfo_rootx() - origin[0], widget.winfo_rooty() - origin[1]
                        right, bottom = left + widget.winfo_width(), top + widget.winfo_height()
                        self.assertGreaterEqual(left, 0, str(widget))
                        self.assertGreaterEqual(top, 0, str(widget))
                        self.assertLessEqual(right, width, str(widget))
                        self.assertLessEqual(bottom, height, str(widget))
                        if isinstance(widget, (ttk.Label, ttk.Button, ttk.Checkbutton)):
                            self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth(), str(widget))
                            self.assertGreaterEqual(widget.winfo_height(), widget.winfo_reqheight(), str(widget))
                        rectangles.append((widget, left, top, right, bottom))
                    for index, (first, left, top, right, bottom) in enumerate(rectangles):
                        for second, other_left, other_top, other_right, other_bottom in rectangles[index + 1:]:
                            self.assertFalse(left < other_right and other_left < right
                                             and top < other_bottom and other_top < bottom,
                                             f"Overlapping home widgets: {first}, {second}")
                    for button in (self.app.product_state_button, self.app.delete_product_button):
                        self.assertTrue(button.winfo_viewable())
                        self.assertEqual(button.instate(["disabled"]), state in ("unselected", "new"))

    def test_product_count_does_not_expand_the_home_or_move_the_work_areas(self):
        self.app.deiconify()
        self.pump()
        widgets = (self.app.tree, self.app.code_entry, self.app.master_price_entry, self.app.ship_button)
        before = [(widget.winfo_y(), widget.winfo_height()) for widget in widgets]
        size = (self.app.winfo_width(), self.app.winfo_height())
        for index in range(20):
            self.store.add_product(f"N{index}", f"追加商品{index}", 6, 0)
        self.select_product("A")
        self.assertEqual((self.app.winfo_width(), self.app.winfo_height()), size)
        self.assertEqual([(widget.winfo_y(), widget.winfo_height()) for widget in widgets], before)

    def test_registration_and_editing_still_use_the_existing_save_button_on_v4(self):
        self.app.new_product()
        self.assertEqual(self.app.save_button.cget("text"), "登録する")
        self.app.code_var.set("NEW4")
        self.app.name_var.set("新商品")
        self.app.case_size_var.set("6")
        self.app.reorder_point_var.set("2")
        self.app.master_price_var.set("100")
        self.app.save_button.invoke()
        self.pump()
        self.assertEqual(self.app.save_button.cget("text"), "変更を保存")
        self.assertEqual(self.app.product_state_button.cget("text"), "無効化")
        self.assertEqual(self.store.get_product("NEW4").stock, 0)
        self.app.name_var.set("変更後の商品")
        self.app.save_button.invoke()
        self.pump()
        self.assertEqual(self.store.get_product("NEW4").name, "変更後の商品")
        self.assertEqual(self.store.get_product("NEW4").sale_unit_price_yen, 100)
        self.assertEqual(self.store.get_product("NEW4").stock, 0)
        self.showerror.assert_not_called()

    def test_unselected_and_new_modes_keep_both_management_buttons_visible_but_inoperable(self):
        for new_mode in (False, True):
            with self.subTest(new_mode=new_mode):
                if new_mode:
                    self.app.new_product()
                else:
                    self.app.tree.selection_remove(self.app.tree.selection())
                    self.app._on_select()
                self.app.deiconify()
                self.pump()
                before = self.snapshot()
                self.assertEqual(len(self.app._lifecycle_buttons), 2)
                for button in self.app._lifecycle_buttons:
                    self.assertTrue(button.winfo_viewable())
                    self.assertTrue(button.instate(["disabled"]))
                    button.invoke()
                self.app.toggle_product_active()
                self.app.delete_product()
                self.assertEqual(self.snapshot(), before)
        self.askyesno.assert_not_called()

    def test_compact_v4_keeps_v3_vertical_positions_and_list_resizing(self):
        path = self.path.parent / "layout-reference-v3.sqlite3"
        schema.create_v3_database(path)
        with closing(InventoryStore(path)) as store:
            store.add_product("A", "在庫商品", 6, 2, sale_unit_price_yen=100)
            store.receive("A", bottles=10)
            reference = InventoryApp(store, db_kind="test")
            try:
                reference.ime_input.backend = FakeIme()
                reference.refresh_products(preferred_code="A")
                reference.deiconify()
                self.app.deiconify()
                tree_heights = []
                for width, height in ((940, 560), (960, 600)):
                    with self.subTest(size=(width, height)):
                        for window in (reference, self.app):
                            window.geometry(f"{width}x{height}")
                            window.update_idletasks()
                            window.update()

                        def positions(window):
                            top = window.winfo_rooty()
                            return [(widget.winfo_rooty() - top, widget.winfo_height()) for widget in (
                                window.tree, window.code_entry, window.master_price_entry, window.ship_button)]

                        self.assertEqual(positions(self.app), positions(reference))
                        tree_heights.append(self.app.tree.winfo_height())
                self.assertGreater(tree_heights[1], tree_heights[0])
            finally:
                reference.destroy()
