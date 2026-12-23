"""Real IME backend/controller with mocked native APIs and headless Tk objects."""

import ctypes
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from tests.test_ime_recovery import Entry, Root, Window
from windows_ime import HalfWidthInput, ImeError, ImeTargetUnavailable, WindowsIme


class CompositeImeTests(unittest.TestCase):
    def setUp(self):
        self.root = Root()
        self.root.hwnd = 2**40 + 11
        self.child = Window(2**40 + 22)
        self.main_entry = Entry(".main", self.root)
        self.child_entry = Entry(".child.quantity", self.child)
        self.contexts = {self.root.hwnd: 2**41 + 11, self.child.hwnd: 2**41 + 22}
        self.opened = {context: True for context in self.contexts.values()}
        self.release_failures = {}
        self.focused_hwnd = None
        self.api = WindowsIme.__new__(WindowsIme)
        self.api.user, self.api.imm = Mock(), Mock()
        self.api.user.IsWindow.side_effect = lambda hwnd: hwnd in self.contexts
        self.api.user.GetFocus.side_effect = lambda: self.focused_hwnd
        self.api.imm.ImmGetContext.side_effect = lambda hwnd: self.contexts[hwnd]
        self.api.imm.ImmGetOpenStatus.side_effect = lambda context: self.opened[context]
        self.api.imm.ImmGetConversionStatus.side_effect = self.read_conversion
        self.api.imm.ImmSetOpenStatus.side_effect = self.set_open
        self.api.imm.ImmReleaseContext.side_effect = self.release
        self.errors = []
        self.controller = HalfWidthInput(self.root, (self.main_entry,),
                                         self.errors.append, backend=self.api)
        self.controller.register_window(self.child, (self.child_entry,))
        self.addCleanup(self.controller.close)

    def read_conversion(self, _context, conversion, sentence):
        conversion._obj.value, sentence._obj.value = 9, 0
        return True

    def set_open(self, context, opened):
        self.opened[context] = bool(opened)
        return True

    def release(self, _hwnd, context):
        failure = self.release_failures.get(context)
        if isinstance(failure, Exception):
            raise failure
        return failure is None

    def focus(self, entry):
        self.root.focus = str(entry)
        self.focused_hwnd = entry.window.hwnd
        self.controller.sync()

    def change_child_context(self):
        context = self.contexts[self.child.hwnd] + 100
        self.contexts[self.child.hwnd] = context
        self.opened[context] = True
        return context

    def test_changed_context_and_failed_release_keep_terminal_type_and_diagnostics(self):
        saved = self.api.capture(self.child.hwnd)
        changed = self.change_child_context()
        self.release_failures[changed] = False
        with self.assertRaises(ImeTargetUnavailable) as caught:
            self.api.apply(saved, restore=True)
        self.assertIn("コンテキストが変わった", str(caught.exception))
        self.assertIn("解放", str(caught.exception))
        self.assertIsInstance(caught.exception.__cause__, ImeTargetUnavailable)
        self.api.imm.ImmSetOpenStatus.assert_not_called()
        self.api.imm.ImmReleaseContext.assert_called_with(self.child.hwnd, changed)

    def assert_composite_recovery(self, release_failure):
        self.focus(self.child_entry)
        saved = self.controller.saved
        self.assertFalse(self.opened[saved.context])
        changed = self.change_child_context()
        self.release_failures[changed] = release_failure
        self.api.imm.ImmSetOpenStatus.reset_mock()
        self.focus(self.main_entry)
        self.assertTrue(self.controller.applied,
                        (self.controller.saved, self.errors, self.opened))
        self.assertEqual(self.controller.saved.hwnd, self.root.hwnd)
        self.assertFalse(self.opened[self.contexts[self.root.hwnd]])
        self.assertTrue(self.opened[changed])
        failure = self.controller.last_restore_failure
        self.assertEqual(failure.state, saved)
        self.assertIn("コンテキストが変わった", failure.reason)
        self.assertIn("解放", failure.reason)
        self.assertTrue(any(failure.reason in message for message in self.errors))
        self.assertEqual(self.api.imm.ImmSetOpenStatus.call_args_list,
                         [unittest.mock.call(self.contexts[self.root.hwnd], False)])
        releases = self.api.imm.ImmReleaseContext.call_count
        self.controller.sync()
        self.assertEqual(self.api.imm.ImmReleaseContext.call_count, releases)
        self.root.focus = ".japanese"
        self.controller.sync()
        self.assertTrue(self.opened[self.contexts[self.root.hwnd]])
        self.assertIsNone(self.controller.saved)
        self.assertEqual(self.controller.last_restore_failure, failure)

    def test_composite_false_release_retires_state_and_allows_other_window_and_restore(self):
        self.assert_composite_recovery(False)

    def test_composite_oserror_release_retires_state_and_allows_other_window_and_restore(self):
        self.assert_composite_recovery(OSError("release API failed"))

    def test_composite_value_error_release_retires_state_and_allows_other_window_and_restore(self):
        self.assert_composite_recovery(ValueError("invalid release value"))

    def test_composite_argument_error_release_retires_state_and_allows_other_window_and_restore(self):
        self.assert_composite_recovery(ctypes.ArgumentError("invalid release argument"))

    def test_context_change_alone_is_terminal_without_mutating_new_context(self):
        self.focus(self.child_entry)
        saved = self.controller.saved
        changed = self.change_child_context()
        self.focus(self.main_entry)
        self.assertTrue(self.controller.applied)
        self.assertTrue(self.opened[changed])
        self.assertEqual(self.controller.last_restore_failure.state, saved)
        self.assertIn("コンテキストが変わった", self.controller.last_restore_failure.reason)

    def test_release_failure_alone_retains_state_and_retries_after_api_recovers(self):
        self.focus(self.child_entry)
        saved = self.controller.saved
        self.release_failures[saved.context] = False
        self.focus(self.main_entry)
        self.assertEqual(self.controller.saved, saved)
        self.assertFalse(self.controller.applied)
        self.assertIsNone(self.controller.last_restore_failure)
        self.assertTrue(self.opened[saved.context])
        self.assertIn("解放", self.errors[-1])
        self.assertTrue(self.opened[self.contexts[self.root.hwnd]])
        self.release_failures.clear()
        self.focus(self.main_entry)
        self.assertTrue(self.controller.applied)
        self.assertEqual(self.controller.saved.hwnd, self.root.hwnd)

    def test_temporary_restore_and_release_failures_both_remain_diagnosable(self):
        self.focus(self.child_entry)
        saved = self.controller.saved
        self.api.imm.ImmSetOpenStatus.side_effect = None
        self.api.imm.ImmSetOpenStatus.return_value = False
        self.release_failures[saved.context] = False
        self.root.focus = ".japanese"
        self.controller.sync()
        self.assertEqual(self.controller.saved, saved)
        self.assertFalse(self.controller.applied)
        self.assertFalse(self.opened[saved.context])
        self.assertIsNone(self.controller.last_restore_failure)
        self.assertIn("切替に失敗", self.errors[-1])
        self.assertIn("解放", self.errors[-1])
        self.api.imm.ImmSetOpenStatus.side_effect = self.set_open
        self.release_failures.clear()
        self.controller.sync()
        self.assertTrue(self.opened[saved.context])
        self.assertIsNone(self.controller.saved)

    def test_capture_read_and_release_failures_are_both_reported_and_release_attempted_once(self):
        context = self.contexts[self.child.hwnd]
        self.api.imm.ImmGetConversionStatus.side_effect = None
        self.api.imm.ImmGetConversionStatus.return_value = False
        self.release_failures[context] = False
        with self.assertRaises(ImeError) as caught:
            self.api.capture(self.child.hwnd)
        self.assertNotIsInstance(caught.exception, ImeTargetUnavailable)
        self.assertIn("入力状態を取得", str(caught.exception))
        self.assertIn("解放", str(caught.exception))
        self.api.imm.ImmReleaseContext.assert_called_once_with(self.child.hwnd, context)

    def test_focus_callback_handles_composite_failure_without_escaping(self):
        self.focus(self.child_entry)
        changed = self.change_child_context()
        self.release_failures[changed] = False
        self.root.after_idle = lambda _callback: "idle-token"
        self.root.after_cancel = lambda _token: None
        self.root.focus = str(self.main_entry)
        self.focused_hwnd = self.root.hwnd
        self.controller._focus_changed(SimpleNamespace(widget=self.main_entry))
        self.assertTrue(self.controller.applied)
        self.assertIsNotNone(self.controller.last_restore_failure)
        self.assertEqual(self.controller.pending, "idle-token")
