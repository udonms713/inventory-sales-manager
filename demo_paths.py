"""The application uses a single demo database and its own backup tree."""
import os
from pathlib import Path
import re
import stat

APP_TITLE = "在庫・入出荷・売上管理システム"
APP_NAME = "InventorySalesManager"
DIRECTORY = APP_NAME + "Demo"
APP_ID = 0x49534D44  # ISMD, SQLite application_id
BACKUP_PREFIX = "inventory-"


def root():
    base = Path(os.environ.get("LOCALAPPDATA", ""))
    if not base.is_absolute() or base.drive.startswith("\\\\") or ".." in base.parts:
        raise ValueError("ローカルのデモ保存先を確認できません。")
    return plain(base / DIRECTORY)


def plain(path):
    path = Path(os.path.abspath(path))
    for item in (path, *path.parents):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
            raise ValueError("リンクを含む場所はデモで使用できません。")
    return path


def database():
    return root() / "data" / "demo.sqlite3"


def check_db(path, mode):
    """Check before SQLite opens any file, including history and backup connections."""
    path = plain(path)
    base = root()
    parts = path.relative_to(base).parts
    staged = (len(parts) == 3 and parts[0] == "data" and
              parts[1].startswith(".seed-") and parts[2] == "demo.sqlite3")
    snapshot = (len(parts) == 3 and parts[0] == "backups" and
                re.fullmatch(r"db-[0-9a-f]{32}", parts[1]))
    pending = snapshot and re.fullmatch(r"\.pending-[0-9a-f]{32}\.sqlite3", path.name)
    saved = snapshot and mode == "ro" and re.fullmatch(
        BACKUP_PREFIX + r"[0-9a-f]{16}-(auto|manual)-\d{8}T\d{12}-[0-9a-f]{32}\.sqlite3", path.name)
    if not (path == database() or staged or pending or saved):
        raise ValueError("デモ専用領域以外のDBは使用できません。")
    for suffix in ("-journal", "-wal", "-shm"):
        plain(str(path) + suffix)
    with path.open("rb") as stream:
        header = stream.read(100)
    if (staged or pending) and mode == "rw" and not header:
        return
    if (header[:16] != b"SQLite format 3\x00" or len(header) != 100 or
            int.from_bytes(header[60:64], "big") != 4 or
            int.from_bytes(header[68:72], "big") != APP_ID):
        raise ValueError("デモ専用v4 DBの識別情報が一致しません。")


def check_csv(path):
    try:
        file = plain(path)
        if file.suffix.lower() != ".csv" or ":" in file.name:
            raise ValueError
    except ValueError:
        raise OSError("リンクを含まないCSVを指定してください。") from None
