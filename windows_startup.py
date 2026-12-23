"""Windows での初回表示と、データを含まない起動通知。"""
import ctypes
from ctypes import wintypes
import sqlite3
import sys
import tkinter as tk

import demo_paths
import schema

APP_USER_MODEL_ID = demo_paths.APP_NAME + ".Demo"


def notice(text, *, error=False):
    stream = sys.stderr if error else sys.stdout
    if stream is not None:
        print(text, file=stream, flush=True)


def failure(stage, exc):
    # 例外本文にはパス、SQL や業務データが含まれることがある。
    if isinstance(exc, schema.DatabaseBusyError):
        reason = schema.DB_BUSY_MESSAGE
    elif isinstance(exc, schema.DatabaseCorruptError):
        reason = "DBの形式または整合性に問題があります。"
    elif isinstance(exc, PermissionError):
        reason = "アクセス権限がありません。"
    elif isinstance(exc, FileNotFoundError):
        reason = "必要なファイルが見つかりません。"
    elif isinstance(exc, sqlite3.Error):
        reason = "SQLiteでデータを確認できません。"
    elif isinstance(exc, tk.TclError):
        reason = "Tkで画面を構成できません。"
    elif isinstance(exc, ValueError):
        reason = "保存場所、デモ識別情報または入力値が不正です。"
    elif isinstance(exc, OSError):
        reason = "Windowsでのファイルまたは画面操作に失敗しました。"
    else:
        reason = "予期しないエラーが発生しました。"
    return f"{stage}に失敗しました。{reason}（{type(exc).__name__}）"


def identify():
    # 最初のウィンドウを作る前に、Python の他のアプリとグループを分ける。
    set_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
    set_id.argtypes = (wintypes.LPCWSTR,)
    set_id.restype = ctypes.c_long
    hr = set_id(APP_USER_MODEL_ID)
    if hr < 0:
        notice(f"Windowsのアプリ識別に失敗しました（0x{hr & 0xffffffff:08X}）。"
               "Alt+Tabで画面を選択してください。", error=True)


def set_icon(root):
    # 倉庫の棚に並ぶ荷物。フォントや外部の画像ファイルには依存しない。
    icons = []
    for scale in (1, 2, 3, 4):
        icon = tk.PhotoImage(master=root, width=16 * scale, height=16 * scale)
        for color, x, y, w, h in (
            ("#123555", 1, 0, 14, 16), ("#123555", 0, 1, 16, 14),
            ("#43D9BB", 2, 3, 5, 4), ("#FFBE5B", 9, 3, 5, 4),
            ("#FFFFFF", 2, 8, 12, 1), ("#43D9BB", 2, 10, 12, 3),
        ):
            icon.put(color, to=(x * scale, y * scale, (x + w) * scale, (y + h) * scale))
        icons.append(icon)
    root.iconphoto(True, *icons)
    root.iconname(demo_paths.APP_TITLE)


class _FlashInfo(ctypes.Structure):
    _fields_ = (("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND),
                ("dwFlags", wintypes.DWORD), ("uCount", wintypes.UINT),
                ("dwTimeout", wintypes.DWORD))


def present(root):
    api = ctypes.windll.user32
    api.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    api.GetAncestor.restype = wintypes.HWND
    api.SetForegroundWindow.argtypes = (wintypes.HWND,)
    api.GetForegroundWindow.restype = wintypes.HWND
    api.FlashWindowEx.argtypes = (ctypes.POINTER(_FlashInfo),)
    hwnd = api.GetAncestor(root.winfo_id(), 2)  # GA_ROOT は Tk の外枠を返す。
    if not hwnd:
        raise OSError("Windowsの親ウィンドウを取得できません。")
    api.SetForegroundWindow(hwnd)
    if api.GetForegroundWindow() != hwnd:
        # FLASHW_TRAY。再要求や常時最前面化は行わない。
        info = _FlashInfo(ctypes.sizeof(_FlashInfo), hwnd, 2, 3, 0)
        api.FlashWindowEx(ctypes.byref(info))
        notice("タスクバーの紺色の棚のアイコンを選ぶか、Alt+Tabで画面を開いてください。")


def backup_notice(result):
    if not result.success:
        reason = {"busy": "ほかの操作が実行中です", "mutex": "排他制御に失敗しました",
                  "source": "元のDBを確認できません", "validation": "データ検証に失敗しました",
                  "creation": "ファイルを作成できません"}.get(result.stage, "画面の警告を確認してください")
        notice(f"起動時バックアップ失敗。{reason}。", error=True)
    elif getattr(result, "state_error", None):
        notice("起動時バックアップ完了。状態記録に失敗しました。", error=True)
    elif getattr(result, "warning", None):
        notice("起動時バックアップ完了。画面の警告を確認してください。", error=True)
    elif result.skipped:
        notice("起動時バックアップ確認完了。変更がないため既存のバックアップを保持しました。")
    else:
        notice("起動時バックアップ完了。")
