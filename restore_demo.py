"""Restore one verified demo backup to the missing demo DB, never overwrite."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile

import backup
import demo_paths
import schema


def restore(filename):
    target = demo_paths.database()
    demo_paths.plain(target.parent).mkdir(exist_ok=True, parents=True)

    def require_absent():
        if any(os.path.lexists(str(target) + ext) for ext in ("", "-wal", "-shm", "-journal")):
            raise ValueError("既存のデモDBと付随ファイルは上書きできません。")

    require_absent()
    if not filename or Path(filename).name != filename or ":" in filename:
        raise ValueError("デモ用バックアップのファイル名だけを指定してください。")
    base = demo_paths.root()
    manager = backup.BackupManager(target, base / "backups", state_root=base / "backup-status")
    source = manager.directory / filename
    if not manager._managed_file(source):
        raise ValueError("このデモのバックアップを確認できません。")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".seed-") as tmp:
        staged = Path(tmp) / target.name
        with closing(schema._connect(source, "ro")) as con:
            con.execute("BEGIN")
            backup.copy_snapshot(con, staged)
        require_absent()
        staged.rename(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("filename")
    try:
        restore(parser.parse_args().filename)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"復元を中止しました。{exc}\n")
    print("デモDBを復元しました。")
