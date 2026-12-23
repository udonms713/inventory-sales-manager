"""IME lifetime recovery without changing native IME settings or opening a GUI."""

from types import SimpleNamespace
import tkinter as tk
import unittest
from unittest.mock import patch

from windows_ime import HalfWidthInput, ImeError, ImeState, ImeTargetUnavailable


class Window:
    def __init__(self, hwnd):
        self.hwnd = hwnd
        self.bindings = {}
        self.id_available = True

    def bind(self, event, callback, **_kwargs):
        self.bindings[event] = callback

    def winfo_id(self):
        if not self.id_available:
            raise tk.TclError("window already destroyed")
        return self.hwnd


class Root(Window):
    _w = "."

    def __init__(self):
        super().__init__(11)
        self.focus = ""
        self.tk = SimpleNamespace(call=lambda *_args: self.focus)


class Entry:
    def __init__(self, path, window):
        self.path, self.window = path, window

    def __str__(self):
        return self.path

    def winfo_exists(self):
        return True

    def cget(self, _key):
        return "normal"

    def winfo_toplevel(self):
        return self.window


class PerWindowIme:
    def __init__(self):
        self.live = {11, 22, 33}
        self.opened = {hwnd: True for hwnd in self.live}
        self.captures = []
        self.changes = []
        self.fail_restore = False

    def is_window(self, hwnd):
        return hwnd in self.live

    def has_focus(self, hwnd):
        return self.is_window(hwnd)

    def capture(self, hwnd):
        self.captures.append(hwnd)
        return ImeState(hwnd, hwnd + 100, self.opened[hwnd], 9, 0)

    def apply(self, saved, *, restore=False):
        self.changes.append((saved.hwnd, restore))
        if not self.is_window(saved.hwnd):
            raise ImeError("invalid HWND")
        if restore and self.fail_restore:
            raise ImeError("temporary restore failure")
        self.opened[saved.hwnd] = saved.opened if restore else False


class ImeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root, self.child = Root(), Window(22)
        self.main_entry = Entry(".main", self.root)
        self.child_entry = Entry(".child.quantity", self.child)
        self.backend, self.errors = PerWindowIme(), []
        self.controller = HalfWidthInput(self.root, (self.main_entry,),
                                         self.errors.append, backend=self.backend)
        self.controller.register_window(self.child, (self.child_entry,))

    def focus(self, entry):
        self.root.focus = str(entry)
        self.controller.sync()

    def destroy_child(self):
        self.child.bindings["<Destroy>"](SimpleNamespace(widget=self.child))
        self.backend.live.remove(22)

    def test_failed_restore_then_destroy_does_not_block_other_window(self):
        self.focus(self.child_entry)
        original = self.controller.saved
        self.assertFalse(self.backend.opened[22])
        self.backend.fail_restore = True
        self.root.focus = ""
        self.controller.sync()
        self.assertEqual(self.controller.saved, original)
        self.destroy_child()
        before = len(self.backend.changes)
        self.backend.fail_restore = False
        self.focus(self.main_entry)
        self.assertTrue(self.controller.applied)
        self.assertEqual(self.controller.saved.hwnd, 11)
        self.assertFalse(self.backend.opened[11])
        self.assertNotIn((22, True), self.backend.changes[before:])
        self.assertNotIn(self.child_entry, self.controller.entries)
        failure = self.controller.last_restore_failure
        self.assertEqual(failure.state, original)
        self.assertTrue(failure.reason)
        self.assertTrue(self.errors)
        self.root.focus = ".japanese"
        self.controller.sync()
        self.assertTrue(self.backend.opened[11])
        self.assertIsNone(self.controller.saved)
        self.assertEqual(self.controller.last_restore_failure, failure)

    def test_native_destroy_without_tk_notification_is_detected(self):
        self.focus(self.child_entry)
        self.backend.live.remove(22)
        before = len(self.backend.changes)
        self.focus(self.main_entry)
        self.assertTrue(self.controller.applied)
        self.assertFalse(self.backend.opened[11])
        self.assertNotIn((22, True), self.backend.changes[before:])
        self.assertEqual(self.controller.last_restore_failure.state.hwnd, 22)

    def test_temporary_failure_on_live_window_can_retry_without_losing_state(self):
        self.focus(self.child_entry)
        original = self.controller.saved
        self.backend.fail_restore = True
        self.focus(self.main_entry)
        self.assertEqual(self.controller.saved, original)
        self.assertEqual(self.backend.captures, [22])
        self.assertFalse(self.controller.applied)
        self.backend.fail_restore = False
        self.focus(self.main_entry)
        self.assertTrue(self.backend.opened[22])
        self.assertFalse(self.backend.opened[11])
        self.assertEqual(self.backend.captures, [22, 11])
        self.assertIsNone(getattr(self.controller, "last_restore_failure", None))

    def test_destroy_handler_does_not_query_destroyed_tk_window_id(self):
        self.focus(self.child_entry)
        self.child.id_available = False
        self.destroy_child()
        self.assertTrue(self.backend.opened[22])
        self.assertIsNone(self.controller.saved)
        self.assertNotIn(self.child_entry, self.controller.entries)

    def test_destroying_another_window_does_not_discard_active_state(self):
        self.focus(self.main_entry)
        original = self.controller.saved
        self.destroy_child()
        self.assertEqual(self.controller.saved, original)
        self.assertTrue(self.controller.applied)
        self.assertFalse(self.backend.opened[11])

    def test_error_notification_after_tk_teardown_does_not_escape(self):
        self.focus(self.child_entry)
        self.backend.fail_restore = True
        def gone(_message):
            raise tk.TclError("status variable destroyed")
        self.controller.on_error = gone
        self.destroy_child()
        self.backend.fail_restore = False
        self.focus(self.main_entry)
        self.assertTrue(self.controller.applied)
        self.assertEqual(self.controller.last_restore_failure.state.hwnd, 22)

    def test_close_failure_is_recorded_without_claiming_restoration(self):
        self.focus(self.main_entry)
        original = self.controller.saved
        self.backend.fail_restore = True
        self.controller.close()
        self.assertTrue(self.controller.closed)
        self.assertFalse(self.backend.opened[11])
        self.assertIsNone(self.controller.saved)
        self.assertEqual(self.controller.last_restore_failure.state, original)

    def test_reused_hwnd_is_not_treated_as_the_original_tk_window(self):
        self.focus(self.child_entry)
        replacement = Window(22)
        entry = Entry(".replacement.quantity", replacement)
        self.controller.register_window(replacement, (entry,))
        self.backend.opened[22] = True
        before = len(self.backend.changes)
        self.focus(entry)
        self.assertTrue(self.controller.applied)
        self.assertFalse(self.backend.opened[22])
        self.assertEqual(self.backend.captures, [22, 22])
        self.assertNotIn((22, True), self.backend.changes[before:])
        self.assertEqual(self.controller.last_restore_failure.state.hwnd, 22)

    def test_changed_context_is_diagnosed_without_blocking_next_window(self):
        self.focus(self.child_entry)
        original_apply = self.backend.apply
        def changed(saved, *, restore=False):
            if saved.hwnd == 22:
                raise ImeTargetUnavailable("context changed")
            return original_apply(saved, restore=restore)
        self.backend.apply = changed
        self.focus(self.main_entry)
        self.assertTrue(self.controller.applied)
        self.assertFalse(self.backend.opened[11])
        self.assertEqual(self.controller.last_restore_failure.reason, "context changed")

    def test_liveness_query_failure_preserves_retryable_state(self):
        self.focus(self.child_entry)
        original = self.controller.saved
        with patch.object(self.backend, "is_window", side_effect=OSError("query failed")):
            self.root.focus = ""
            self.controller.sync()
        self.assertEqual(self.controller.saved, original)
        self.assertIsNone(self.controller.last_restore_failure)
        self.controller.restore()
        self.assertIsNone(self.controller.saved)
        self.assertTrue(self.backend.opened[22])

    def test_cancel_after_tcl_teardown_still_restores_and_closes(self):
        self.focus(self.main_entry)
        self.controller.pending = "idle-token"
        def gone(_identifier):
            raise tk.TclError("interpreter destroyed")
        self.root.after_cancel = gone
        self.controller.close()
        self.assertTrue(self.controller.closed)
        self.assertIsNone(self.controller.pending)
        self.assertIsNone(self.controller.saved)
        self.assertTrue(self.backend.opened[11])
