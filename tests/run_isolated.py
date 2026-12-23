"""可視デスクトップを切り替えず、専用のWindowsデスクトップでテストを実行する。"""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import uuid


def main():
    if os.name != "nt":
        raise SystemExit("この実行器はWindows専用です。")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateDesktopW.argtypes = (
        wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    )
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.CloseDesktop.argtypes = (wintypes.HANDLE,)
    user32.CloseDesktop.restype = wintypes.BOOL
    name = "InventoryTests_" + uuid.uuid4().hex
    desktop = user32.CreateDesktopW(name, None, None, 0, 0x01FF, None)
    if not desktop:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        startup = subprocess.STARTUPINFO()
        startup.lpDesktop = name
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0
        arguments = sys.argv[1:] or ["-m", "unittest", "discover", "-s", "tests", "-v"]
        result = subprocess.run(
            [sys.executable, "-B", *arguments], startupinfo=startup,
            cwd=Path(__file__).resolve().parents[1],
        )
        return result.returncode
    finally:
        user32.CloseDesktop(desktop)


if __name__ == "__main__":
    sys.exit(main())
