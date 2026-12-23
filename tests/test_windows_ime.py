"""IME API contracts and real Tk focus routing; no user IME settings are changed."""

import ctypes
from ctypes import wintypes
from types import SimpleNamespace
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch

from windows_ime import HalfWidthInput, ImeError, ImeState, WindowsIme


class WindowsImeApiTests(unittest.TestCase):
    def setUp(self):
        self.api = WindowsIme.__new__(WindowsIme)
        self.api.user = Mock()
        self.api.imm = Mock()
        self.hwnd, self.context = 2**40 + 3, 2**41 + 7
        self.opened = True
        self.conversion = 9
        self.api.user.IsWindow.return_value = True
        self.api.user.GetFocus.return_value = self.hwnd
        self.api.imm.ImmGetContext.return_value = self.context
        self.api.imm.ImmReleaseContext.return_value = True
        self.api.imm.ImmGetOpenStatus.side_effect = lambda _context: self.opened
        def conversion(_context, value, sentence):
            value._obj.value = self.conversion
            sentence._obj.value = 0
            return True
        self.api.imm.ImmGetConversionStatus.side_effect = conversion
        def set_open(_context, opened):
            self.opened = bool(opened)
            return True
        self.api.imm.ImmSetOpenStatus.side_effect = set_open

    def test_pointer_sized_handle_prototypes(self):
        with patch("windows_ime.ctypes.WinDLL", side_effect=[Mock(), Mock()]):
            api = WindowsIme()
        self.assertIs(api.imm.ImmGetContext.restype, wintypes.HANDLE)
        self.assertIs(api.user.GetFocus.restype, wintypes.HWND)
        self.assertEqual(ctypes.sizeof(api.imm.ImmGetContext.restype), ctypes.sizeof(ctypes.c_void_p))
        self.assertIs(api.imm.ImmSetOpenStatus.argtypes[0], wintypes.HANDLE)

    def test_capture_close_verify_and_restore_use_same_64bit_context(self):
        state = self.api.capture(self.hwnd)
        self.assertEqual(state, ImeState(self.hwnd, self.context, True, 9, 0))
        self.api.apply(state)
        self.assertFalse(self.opened)
        self.api.apply(state, restore=True)
        self.assertTrue(self.opened)
        for call in self.api.imm.ImmReleaseContext.call_args_list:
            self.assertEqual(call.args, (self.hwnd, self.context))

    def test_invalid_window_or_missing_context_never_mutates(self):
        self.api.user.IsWindow.return_value = False
        with self.assertRaises(ImeError):
            self.api.capture(self.hwnd)
        self.api.imm.ImmGetContext.assert_not_called()
        self.api.user.IsWindow.return_value = True
        self.api.imm.ImmGetContext.return_value = None
        with self.assertRaises(ImeError):
            self.api.capture(self.hwnd)
        self.api.imm.ImmSetOpenStatus.assert_not_called()
        self.api.imm.ImmReleaseContext.assert_not_called()

    def test_read_failure_releases_context(self):
        self.api.imm.ImmGetConversionStatus.side_effect = None
        self.api.imm.ImmGetConversionStatus.return_value = False
        with self.assertRaises(ImeError):
            self.api.capture(self.hwnd)
        self.api.imm.ImmReleaseContext.assert_called_once_with(self.hwnd, self.context)

    def test_set_failure_releases_and_does_not_report_success(self):
        state = self.api.capture(self.hwnd)
        self.api.imm.ImmSetOpenStatus.side_effect = None
        self.api.imm.ImmSetOpenStatus.return_value = False
        with self.assertRaises(ImeError):
            self.api.apply(state)
        self.assertTrue(self.opened)
        self.assertEqual(self.api.imm.ImmReleaseContext.call_count, 2)

    def test_acknowledged_but_unchanged_mode_is_failure(self):
        state = self.api.capture(self.hwnd)
        self.api.imm.ImmSetOpenStatus.side_effect = lambda *_args: True
        with self.assertRaises(ImeError):
            self.api.apply(state)

    def test_changed_context_is_not_mutated(self):
        state = self.api.capture(self.hwnd)
        self.api.imm.ImmGetContext.return_value = self.context + 1
        with self.assertRaises(ImeError):
            self.api.apply(state, restore=True)
        self.api.imm.ImmSetOpenStatus.assert_not_called()

    def test_release_failure_is_reported(self):
        self.api.imm.ImmReleaseContext.return_value = False
        with self.assertRaisesRegex(ImeError, "解放"):
            self.api.capture(self.hwnd)

    def test_conversion_restore_failure_is_reported(self):
        state = self.api.capture(self.hwnd)
        self.conversion = 0
        self.api.imm.ImmSetConversionStatus.return_value = False
        with self.assertRaisesRegex(ImeError, "変換モード"):
            self.api.apply(state, restore=True)

    def test_api_oserror_still_releases_context(self):
        self.api.imm.ImmGetOpenStatus.side_effect = OSError("injected")
        with self.assertRaises(OSError):
            self.api.capture(self.hwnd)
        self.api.imm.ImmReleaseContext.assert_called_once()


class FakeIme:
    def __init__(self):
        self.opened = True
        self.focused = True
        self.captures = []
        self.changes = []
        self.fail = False

    def has_focus(self, hwnd):
        return self.focused

    def capture(self, hwnd):
        self.captures.append(hwnd)
        return ImeState(hwnd, 2**40, self.opened, 9, 0)

    def apply(self, saved, *, restore=False):
        self.changes.append((saved.hwnd, restore))
        if self.fail:
            raise ImeError("injected")
        self.opened = saved.opened if restore else False


class ImeFocusTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        self.entries = [ttk.Entry(self.root) for _ in range(6)]
        for entry in self.entries:
            entry.pack()
        self.japanese = ttk.Entry(self.root)
        self.japanese.pack()
        self.backend = FakeIme()
        self.errors = []
        self.controller = HalfWidthInput(self.root, self.entries, self.errors.append, backend=self.backend)
        self.addCleanup(self.controller.close)
        self.pump()

    def pump(self):
        self.root.update_idletasks()
        self.root.update()

    def focus(self, entry):
        entry.focus_force()
        self.pump()
        self.controller.sync()

    def test_six_entries_close_ime_and_restore_original_japanese_state(self):
        for entry in self.entries:
            self.focus(entry)
            self.assertFalse(self.backend.opened)
            self.assertTrue(self.controller.applied)
        self.assertEqual(self.backend.captures, [self.root.winfo_id()])
        self.focus(self.japanese)
        self.assertTrue(self.backend.opened)
        self.assertIsNone(self.controller.saved)
        self.assertEqual(self.errors, [])

    def test_original_closed_state_is_not_forced_to_japanese(self):
        self.backend.opened = False
        self.focus(self.entries[0])
        self.focus(self.japanese)
        self.assertFalse(self.backend.opened)

    def test_unregistered_tcl_windows_restore_through_focus_events(self):
        callbacks = []
        self.root.report_callback_exception = lambda *args: callbacks.append(args)
        for name in ('internal_one', 'different_internal_name'):
            path = '.' + name
            self.root.tk.call('entry', path)
            self.root.tk.call('pack', path)
            self.focus(self.entries[0])
            self.root.tk.call('focus', '-force', path)
            self.pump()
            self.assertEqual(str(self.root.tk.call('focus')), path)
            self.assertEqual(callbacks, [])
            self.assertTrue(self.backend.opened)
            self.assertIsNone(self.controller.saved)
            before = len(self.backend.changes)
            for _ in range(3):
                self.root.tk.call('event', 'generate', path, '<FocusIn>')
            self.pump()
            self.assertEqual(len(self.backend.changes), before)
            self.root.tk.call('destroy', path)

    def test_no_focus_and_destroyed_registered_entry_restore(self):
        self.focus(self.entries[0])
        # Windowsではfocus ""がフォーカスを解除しないため、空のTcl応答を注入する。
        no_focus = SimpleNamespace(_w=self.root._w, tk=SimpleNamespace(call=lambda *args: ''))
        with patch.object(self.controller, 'root', no_focus):
            self.controller.sync()
        self.assertTrue(self.backend.opened)
        self.focus(self.entries[0])
        self.entries[0].destroy()
        self.pump()
        self.controller.sync()
        self.assertTrue(self.backend.opened)
        self.assertIsNone(self.controller.saved)
        self.assertEqual(self.errors, [])

    def test_internal_focus_restore_failure_retains_saved_state(self):
        self.focus(self.entries[0])
        saved = self.controller.saved
        self.backend.fail = True
        self.root.tk.call('entry', '.internal_failure')
        self.root.tk.call('pack', '.internal_failure')
        self.root.tk.call('focus', '-force', '.internal_failure')
        self.pump()
        self.assertEqual(self.controller.saved, saved)
        self.assertFalse(self.controller.applied)
        self.assertTrue(self.errors)
        self.backend.fail = False
        self.controller.sync()
        self.assertIsNone(self.controller.saved)
        self.assertTrue(self.backend.opened)

    def test_other_window_restores_only_original_window_context(self):
        self.focus(self.entries[0])
        other = tk.Toplevel(self.root)
        text = ttk.Entry(other)
        text.pack()
        try:
            self.focus(text)
            self.assertTrue(self.backend.opened)
            self.assertTrue(all(hwnd == self.root.winfo_id() for hwnd, _ in self.backend.changes))
        finally:
            other.destroy()

    def test_readonly_and_disabled_entries_are_not_targets(self):
        for state in ("readonly", "disabled"):
            self.entries[0].configure(state=state)
            self.focus(self.entries[0])
            self.assertFalse(self.controller.applied)
        self.assertEqual(self.backend.captures, [])

    def test_failed_switch_is_visible_and_restore_can_retry(self):
        self.backend.fail = True
        self.focus(self.entries[0])
        self.assertFalse(self.controller.applied)
        self.assertTrue(self.errors)
        self.assertIsNotNone(self.controller.saved)
        self.focus(self.japanese)
        self.assertIsNotNone(self.controller.saved)
        self.backend.fail = False
        self.controller.restore()
        self.assertIsNone(self.controller.saved)
        self.assertTrue(self.backend.opened)

    def test_late_callback_after_native_focus_leaves_cannot_close_foreign_ime(self):
        self.focus(self.entries[0])
        self.backend.focused = False
        self.controller.sync()
        self.assertFalse(self.controller.applied)
        self.assertTrue(self.backend.opened)

    def test_close_restores_and_prevents_pending_focus_work(self):
        self.focus(self.entries[0])
        self.controller.close()
        self.assertTrue(self.backend.opened)
        changes = len(self.backend.changes)
        self.controller._focus_changed(SimpleNamespace())
        self.pump()
        self.assertEqual(len(self.backend.changes), changes)

    def test_native_focus_matches_tk_toplevel_not_entry_hwnd(self):
        # Real HWND routing only: this test never reads or changes the user's IME mode.
        api = WindowsIme()
        self.focus(self.entries[0])
        self.assertNotEqual(self.entries[0].winfo_id(), self.root.winfo_id())
        self.assertEqual(api.user.GetFocus(), self.root.winfo_id())
        self.assertTrue(api.has_focus(self.root.winfo_id()))


if __name__ == "__main__":
    unittest.main()
