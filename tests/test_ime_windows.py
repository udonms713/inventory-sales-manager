import unittest
from unittest.mock import patch
from tests import test_empty_new_defaults
from tests.test_windows_ime import FakeIme

class WindowImeTests(unittest.TestCase):
    setUp = test_empty_new_defaults.EmptyNewDefaultsTests.setUp

    def test_real_combobox_popdowns_mouse_keyboard_escape_and_toplevels(self):
        ui = self.ui
        backend = FakeIme()
        ui.ime_input.backend = backend
        callbacks = []
        ui.report_callback_exception = lambda *args: callbacks.append(args)
        self.store.add_product('A1', 'ノート', 6, 0)
        ui.refresh_products(preferred_code='A1')
        adjustment = ui.open_adjustment()
        history = ui.open_history('stock')
        for window, entry, combo in (
            (adjustment, adjustment.quantity_entry, adjustment.reason_combo),
            (history, history.date_start_entry, history.kind_combo),
        ):
            for method in ('mouse', 'keyboard', 'escape'):
                entry.focus_force()
                ui.update()
                self.assertFalse(backend.opened)
                combo.focus_force()
                ui.update()
                if method == 'mouse':
                    combo.event_generate('<ButtonPress-1>', x=combo.winfo_width()-5, y=8)
                    combo.event_generate('<ButtonRelease-1>', x=combo.winfo_width()-5, y=8)
                else:
                    combo.event_generate('<KeyPress-Down>')
                ui.update()
                popdown = str(ui.tk.call('ttk::combobox::PopdownWindow', str(combo)))
                listbox = popdown + '.f.l'
                self.assertTrue(int(ui.tk.call('winfo', 'ismapped', popdown)))
                self.assertEqual(str(ui.tk.call('focus')), listbox)
                with self.assertRaises(KeyError):
                    ui.nametowidget(listbox)
                self.assertEqual(callbacks, [])
                self.assertTrue(backend.opened)
                self.assertIsNone(ui.ime_input.saved)
                if method == 'escape':
                    ui.tk.call('event', 'generate', listbox, '<KeyPress-Escape>')
                elif method == 'keyboard':
                    for _ in combo['values']:
                        ui.tk.call('event', 'generate', listbox, '<KeyPress-Down>')
                    ui.tk.call('event', 'generate', listbox, '<KeyPress-Return>')
                else:
                    ui.tk.call('event', 'generate', listbox, '<Motion>', '-x', 8, '-y', 5)
                    ui.tk.call('event', 'generate', listbox, '<ButtonPress-1>', '-x', 8, '-y', 5)
                    ui.tk.call('event', 'generate', listbox, '<ButtonRelease-1>', '-x', 8, '-y', 5)
                ui.update()
                self.assertFalse(int(ui.tk.call('winfo', 'ismapped', popdown)))
                self.assertEqual(callbacks, [])
                if method == 'keyboard' and window is adjustment:
                    self.assertEqual(adjustment.reason_var.get(), 'その他')
                    adjustment.reason_text_entry.focus_force()
                    ui.update()
                    self.assertTrue(backend.opened)
                entry.focus_force()
                ui.update()
                self.assertFalse(backend.opened)
                before = len(backend.changes)
                for _ in range(3):
                    entry.event_generate('<FocusIn>')
                ui.update()
                self.assertEqual(len(backend.changes), before)
            window.destroy()
            ui.update()
            self.assertTrue(backend.opened)
        self.assertEqual(callbacks, [])

    def test_all_window_targets_and_japanese_restore(self):
        ui = self.ui
        backend = FakeIme()
        ui.ime_input.backend = backend
        self.store.add_product("A1", "ノート", 6, 0)
        ui.refresh_products(preferred_code="A1")
        adjustment = ui.open_adjustment()
        history = ui.open_history("stock")
        self.assertIn(adjustment.quantity_entry, ui.ime_input.entries)
        self.assertIn(history.date_start_entry, ui.ime_input.entries)
        self.assertIn(history.date_end_entry, ui.ime_input.entries)
        self.assertNotIn(history.code_entry, ui.ime_input.entries)
        self.assertNotIn(adjustment.reason_text_entry, ui.ime_input.entries)
        for entry in (ui.code_entry, adjustment.quantity_entry, history.date_start_entry,
                      history.date_end_entry):
            if str(entry['state']) != 'normal':
                continue
            entry.focus_force()
            ui.update()
            ui.ime_input.sync()
            self.assertFalse(backend.opened)
        history.code_entry.focus_force()
        ui.update()
        ui.ime_input.sync()
        self.assertTrue(backend.opened)
        adjustment.reason_var.set("その他")
        adjustment.reason_text_entry.focus_force()
        ui.update()
        self.assertTrue(backend.opened)
        adjustment.reason_text_var.set("棚卸確認")
        self.assertEqual(adjustment.reason_text_var.get(), "棚卸確認")
        adjustment.quantity_entry.focus_force()
        ui.update()
        before = len(backend.changes)
        ui.ime_input.sync()
        ui.ime_input.sync()
        self.assertEqual(len(backend.changes), before)
        adjustment.destroy()
        ui.update()
        self.assertTrue(backend.opened)
        self.assertNotIn(adjustment.quantity_entry, ui.ime_input.entries)

    def test_signed_validation_unchanged(self):
        from stock_gui import parse_adjustment_quantity
        self.assertEqual(parse_adjustment_quantity('+12'), 12)
        self.assertEqual(parse_adjustment_quantity('-5'), -5)

    def test_registration_is_idempotent(self):
        self.store.add_product("A1", "商品", 6, 0)
        self.ui.refresh_products(preferred_code="A1")
        window = self.ui.open_adjustment()
        controller = self.ui.ime_input
        before = controller.entries
        binding = window.bind("<FocusIn>")
        controller.register_window(window, (window.quantity_entry,))
        self.assertEqual(controller.entries, before)
        self.assertEqual(window.bind("<FocusIn>"), binding)

    def test_failed_cross_window_restore_prevents_new_capture(self):
        import tkinter as tk
        from tkinter import ttk
        controller = self.ui.ime_input
        backend = FakeIme()
        controller.backend = backend
        window = tk.Toplevel(self.ui)
        entry = ttk.Entry(window)
        entry.pack()
        controller.register_window(window, (entry,))
        self.ui.code_entry.focus_force()
        self.ui.update()
        self.assertTrue(controller.applied)
        original = controller.saved
        backend.fail = True
        entry.focus_force()
        self.ui.update()
        controller.sync()
        self.assertFalse(controller.applied)
        self.assertEqual(controller.saved, original)
        self.assertEqual(backend.captures, [self.ui.winfo_id()])
        backend.fail = False
        controller.sync()
        self.assertEqual(controller.saved.hwnd, window.winfo_id())
        window.destroy()

    def test_failed_toplevel_restore_destruction_allows_main_and_japanese_input(self):
        import tkinter as tk
        from tkinter import ttk
        from tests.test_ime_recovery import PerWindowIme
        ui = self.ui
        window = tk.Toplevel(ui)
        entry = ttk.Entry(window)
        entry.pack()
        main_hwnd, child_hwnd = ui.winfo_id(), window.winfo_id()
        backend = PerWindowIme()
        backend.live = {main_hwnd, child_hwnd}
        backend.opened = {hwnd: True for hwnd in backend.live}
        ui.ime_input.backend = backend
        ui.ime_input.register_window(window, (entry,))
        callbacks = []
        ui.report_callback_exception = lambda *args: callbacks.append(args)
        entry.focus_force()
        ui.update()
        self.assertFalse(backend.opened[child_hwnd])
        backend.fail_restore = True
        window.destroy()
        backend.live.remove(child_hwnd)
        backend.fail_restore = False
        ui.code_entry.focus_force()
        ui.update()
        self.assertEqual(callbacks, [])
        self.assertTrue(ui.ime_input.applied)
        self.assertEqual(ui.ime_input.saved.hwnd, main_hwnd)
        self.assertFalse(backend.opened[main_hwnd])
        self.assertEqual(ui.ime_input.last_restore_failure.state.hwnd, child_hwnd)
        ui.search_entry.focus_force()
        ui.update()
        self.assertTrue(backend.opened[main_hwnd])
        self.assertIsNone(ui.ime_input.saved)
        self.assertEqual(callbacks, [])
        # IME recovery must not gate business actions or history searches.
        ui.code_var.set("IME001")
        ui.name_var.set("復元失敗後の商品")
        ui.case_size_var.set("6")
        ui.reorder_point_var.set("0")
        ui.save_product()
        ui.name_var.set("復元失敗後の編集")
        ui.save_product()
        ui.receive_units_var.set("4")
        ui.receive_stock()
        ui.ship_quantity_var.set("1")
        ui.ship_stock()
        adjustment = ui.open_adjustment()
        adjustment.quantity_var.set("1")
        adjustment.reason_var.set("その他")
        adjustment.reason_text_var.set("復元失敗後の調整")
        with patch("stock_gui.messagebox.askyesno", return_value=True):
            adjustment.save_adjustment()
        self.assertEqual(self.store.get_product("IME001").stock, 4)
        self.assertEqual(self.store.get_product("IME001").name, "復元失敗後の編集")
        history = ui.open_history("stock")
        self.assertTrue(history.search())
        self.assertEqual(len(history.pager.items), 3)
        adjustment.destroy()
        history.destroy()
        ui.update()
        self.assertEqual(callbacks, [])
