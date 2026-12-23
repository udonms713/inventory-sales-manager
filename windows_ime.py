"""対象Entryだけの一時的なIMEオフ。OS設定・キーボード配列は変更しない。

TkのWindows実装はトップレベルのクライアントHWNDにネイティブフォーカスを
置く（tkWinWm.c: WM_SETFOCUS / ActivateWindow）。EntryのHWNDは使用しない。
"""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import sys
import tkinter as tk


class ImeError(RuntimeError):
    pass


class ImeTargetUnavailable(ImeError):
    """The saved HWND/context can no longer be safely restored."""


@dataclass(frozen=True)
class ImeState:
    hwnd: int
    context: int
    opened: bool
    conversion: int
    sentence: int


@dataclass(frozen=True)
class ImeRestoreFailure:
    """Unconfirmed restoration, retained for diagnosis rather than retry."""

    state: ImeState
    reason: str


class WindowsIme:
    def __init__(self):
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.imm = ctypes.WinDLL("imm32", use_last_error=True)
        for library, name, arguments, result in (
            (self.user, "GetFocus", [], wintypes.HWND),
            (self.user, "IsWindow", [wintypes.HWND], wintypes.BOOL),
            (self.imm, "ImmGetContext", [wintypes.HWND], wintypes.HANDLE),
            (self.imm, "ImmReleaseContext", [wintypes.HWND, wintypes.HANDLE], wintypes.BOOL),
            (self.imm, "ImmGetOpenStatus", [wintypes.HANDLE], wintypes.BOOL),
            (self.imm, "ImmSetOpenStatus", [wintypes.HANDLE, wintypes.BOOL], wintypes.BOOL),
            (self.imm, "ImmGetConversionStatus", [wintypes.HANDLE,
                ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            (self.imm, "ImmSetConversionStatus", [wintypes.HANDLE, wintypes.DWORD,
                wintypes.DWORD], wintypes.BOOL),
        ):
            function = getattr(library, name)
            function.argtypes, function.restype = arguments, result

    def is_window(self, hwnd):
        return bool(self.user.IsWindow(hwnd))

    def has_focus(self, hwnd):
        return self.is_window(hwnd) and self.user.GetFocus() == hwnd

    @contextmanager
    def _context(self, hwnd):
        if not self.is_window(hwnd):
            raise ImeTargetUnavailable("IMEの対象ウィンドウが無効です。")
        context = self.imm.ImmGetContext(hwnd)
        if not context:
            raise ImeError("IMEコンテキストを取得できません。")
        operation_error = None
        try:
            yield context
        except Exception as exc:
            operation_error = exc
            raise
        finally:
            try:
                if not self.imm.ImmReleaseContext(hwnd, context):
                    raise ImeError("IMEコンテキストを解放できませんでした。")
            except (ImeError, OSError, ValueError, ctypes.ArgumentError) as release_error:
                if operation_error is None:
                    raise
                # Cleanup must not turn a known obsolete target into a retryable
                # failure. Preserve the primary cause and report both failures.
                error_type = (ImeTargetUnavailable if isinstance(operation_error, ImeTargetUnavailable)
                              else ImeError)
                raise error_type(f"{operation_error} コンテキスト解放時のエラー：{release_error}") from operation_error

    def _read(self, hwnd, context):
        conversion, sentence = wintypes.DWORD(), wintypes.DWORD()
        if not self.imm.ImmGetConversionStatus(context, ctypes.byref(conversion), ctypes.byref(sentence)):
            raise ImeError("IMEの入力状態を取得できません。")
        return ImeState(hwnd, context, bool(self.imm.ImmGetOpenStatus(context)),
                        conversion.value, sentence.value)

    def capture(self, hwnd):
        with self._context(hwnd) as context:
            return self._read(hwnd, context)

    def _open(self, context, opened):
        if not self.imm.ImmSetOpenStatus(context, opened):
            raise ImeError("IMEの切替に失敗しました。入力モードを確認してください。")
        if bool(self.imm.ImmGetOpenStatus(context)) != opened:
            raise ImeError("IMEの切替を確認できません。入力モードを確認してください。")

    def apply(self, saved, *, restore=False):
        with self._context(saved.hwnd) as context:
            if context != saved.context:
                raise ImeTargetUnavailable("IMEコンテキストが変わったため変更を中止しました。")
            if restore:
                current = self._read(saved.hwnd, context)
                if (current.conversion, current.sentence) != (saved.conversion, saved.sentence):
                    # Windows 8以降の日本語IMEには制約がある。失敗を成功扱いしない。
                    if not self.imm.ImmSetConversionStatus(context, saved.conversion, saved.sentence):
                        raise ImeError("IMEの変換モードを復元できませんでした。")
                self._open(context, saved.opened)
                if self._read(saved.hwnd, context) != saved:
                    raise ImeError("IMEの入力状態の復元を確認できませんでした。")
            else:
                self._open(context, False)


class HalfWidthInput:
    """対象間の移動では元状態を保持し、対象外・他ウィンドウへ移ると復元する。"""

    def __init__(self, root, entries, on_error, *, backend=None):
        self.root, self.entries, self.on_error = root, tuple(entries), on_error
        self.backend = backend
        self.saved = None
        self._saved_window = None
        self.last_restore_failure = None
        self.applied = False
        self.pending = None
        self.closed = False
        if self.backend is None and sys.platform == "win32":
            try:
                self.backend = WindowsIme()
            except (OSError, AttributeError) as exc:
                self._report(f"IME制御を初期化できませんでした：{exc}")
        root.bind("<FocusIn>", self._focus_changed, add="+")
        root.bind("<FocusOut>", self._focus_changed, add="+")

    def register_window(self, window, entries):
        """同じ制御器でToplevelを管理し、復元と次の取得を直列化する。"""
        entries = tuple(entries)
        if getattr(window, "_half_width_registered", False):
            return
        window._half_width_registered = True
        self.entries += entries
        window.bind("<FocusIn>", self._focus_changed, add="+")
        window.bind("<FocusOut>", self._focus_changed, add="+")

        def destroyed(event):
            if event.widget is window:
                # Tk identifiers may already be unavailable during Destroy.
                if self.saved is not None and self._saved_window is window:
                    self.restore()
                    if self.saved is not None:
                        self._retire_saved("対象ウィンドウの破棄により再試行できません。")
                self.entries = tuple(entry for entry in self.entries if entry not in entries)
        window.bind("<Destroy>", destroyed, add="+")

    def _focus_changed(self, _event):
        if self.closed:
            return
        # 復元はFocusOutで直ちに行い、フォーカス確定後にも対象を再確認する。
        self.sync()
        if self.pending is None:
            try:
                self.pending = self.root.after_idle(self._after_focus)
            except tk.TclError:
                # No callback can be scheduled after the Tcl window is gone.
                pass

    def _after_focus(self):
        self.pending = None
        self.sync()

    def sync(self):
        if self.closed or self.backend is None:
            return
        try:
            # Tcl内部ウィンドウはPythonのchildrenに存在するとは限らない。
            # 任意のパスをnametowidgetへ渡さず、登録済みEntryだけを解決する。
            try:
                path = str(self.root.tk.call("focus", "-displayof", self.root._w))
                focused = next((entry for entry in self.entries
                                if str(entry) == path and entry.winfo_exists()), None)
                target = focused is not None and str(focused.cget("state")) == "normal"
            except tk.TclError:
                # 破棄中はフォーカス先やEntryの問い合わせ自体が無効になり得る。
                target = False
            if not target:
                self.restore()
                return
            window = focused.winfo_toplevel()
            hwnd = window.winfo_id()
            if not self.backend.has_focus(hwnd):
                self.restore()
                return
            if (self.saved is not None and self.saved.hwnd == hwnd
                    and self._saved_window is not window):
                self._retire_saved("HWNDが別のTkウィンドウで再利用されたため復元できません。")
            if self.saved is not None and self.saved.hwnd != hwnd:
                self.restore()
                if self.saved is not None:
                    return
            if self.applied:
                return
            if self.saved is None:
                self.saved = self.backend.capture(hwnd)
                self._saved_window = window
            self.backend.apply(self.saved)
            self.applied = True
        except ImeTargetUnavailable as exc:
            self._retire_saved(str(exc))
        except (ImeError, OSError, ValueError, ctypes.ArgumentError, tk.TclError) as exc:
            self.applied = False
            self._report(f"半角入力の自動切替：{exc}")

    def _report(self, message):
        try:
            self.on_error(message)
        except tk.TclError:
            # A destroyed status widget must not turn an IME failure into a
            # Tk callback exception. Terminal failures remain in diagnostics.
            pass

    def _retire_saved(self, reason):
        if self.saved is None:
            self._report(f"IMEの状態復元を確認できません：{reason}")
            return
        self.last_restore_failure = ImeRestoreFailure(self.saved, reason)
        self.saved = None
        self._saved_window = None
        self.applied = False
        self._report("IMEの状態復元は未確認です。入力モードを確認してください。"
                     f" {reason}")

    def restore(self):
        if self.saved is None:
            return
        self.applied = False
        try:
            is_window = getattr(self.backend, "is_window", None)
            if is_window is not None and not is_window(self.saved.hwnd):
                raise ImeTargetUnavailable("IMEの対象ウィンドウが無効です。")
            self.backend.apply(self.saved, restore=True)
        except ImeTargetUnavailable as exc:
            self._retire_saved(str(exc))
        except (ImeError, OSError, ValueError, ctypes.ArgumentError) as exc:
            # A live target can still recover from a temporary API failure.
            self._report(f"IMEの状態復元：{exc}")
        else:
            self.saved = None
            self._saved_window = None

    def close(self):
        self.closed = True
        if self.pending is not None:
            try:
                self.root.after_cancel(self.pending)
            except tk.TclError:
                pass
            self.pending = None
        self.restore()
        if self.saved is not None:
            self._retire_saved("IME制御の終了により再試行できません。")
