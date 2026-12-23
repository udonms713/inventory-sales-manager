"""Restore a verified backup into a new database; never replace an existing file."""

import argparse
from contextlib import closing
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import sys
import tempfile

import backup
import schema


SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class RestoreError(ValueError):
    """The requested restore cannot safely create a new database."""


def _absolute_path(value, label):
    # Inspect the spelling before Path/resolve can discard components. Ordinary
    # Win32 paths and UNC shares are supported; device/extended namespaces and
    # aliases (trailing dots/spaces, ADS, reserved devices) are intentionally not.
    if os.name == "nt":
        spelling = os.fspath(value).replace("/", "\\")
        if spelling.startswith(("\\\\?\\", "\\\\.\\", "\\??\\")):
            raise RestoreError(f"{label}に特殊なWindows名前空間は使用できません。")
        if re.match(r"^[a-zA-Z]:\\", spelling):
            components = spelling[3:].split("\\")
        elif spelling.startswith("\\\\"):
            components = spelling[2:].split("\\")
            if len(components) < 2 or not all(components[:2]):
                raise RestoreError(f"{label}には通常のUNC絶対パスを指定してください。")
        else:
            raise RestoreError(f"{label}には絶対パスを指定してください。")
        for component in components:
            if (component.endswith((".", " ")) or
                    any(ord(char) < 32 or char in '<>:"|?*' for char in component) or
                    PureWindowsPath(component).is_reserved()):
                raise RestoreError(f"{label}に曖昧なWindowsパス成分は使用できません。")
    path = Path(value)
    if not path.is_absolute():
        raise RestoreError(f"{label}には絶対パスを指定してください。")
    return path


def _sidecars(path):
    return tuple(Path(str(path) + suffix) for suffix in SIDECAR_SUFFIXES)


def _require_target_absent(path):
    # lexists also refuses dangling symlinks, which Path.exists would miss.
    if os.path.lexists(path):
        raise RestoreError("復元先が存在します。既存ファイルには上書きできません。")
    if any(os.path.lexists(sidecar) for sidecar in _sidecars(path)):
        raise RestoreError("復元先にWAL・SHM・journalがあります。状態を確認してください。")


def _publish_no_replace(staged, target):
    """Atomically create a name without the overwrite behavior of rename."""
    _require_target_absent(target)
    # Staging is in the destination directory, hence on the same filesystem.
    # Windows rename() refuses an existing destination, including one created
    # after the check. POSIX rename() can overwrite, so use link() there.
    # Unsupported publication fails safely; never fall back to replace().
    if os.name == "nt":
        os.rename(staged, target)
    else:
        os.link(staged, target)


def restore_database(source_path, target_path):
    """Validate, restore via SQLite Backup API, then publish a new file.

    Only explicit absolute paths are accepted. The source must be a closed,
    standalone backup: opening a live WAL database read-only can itself create
    shared-memory files, so WAL/recovery state is refused before connecting.
    No schema initialization, repair, migration or source writes are performed.
    """
    source = _absolute_path(source_path, "復元元")
    target = _absolute_path(target_path, "復元先")
    if os.path.normcase(str(source.resolve())) == os.path.normcase(str(target.resolve())):
        raise RestoreError("復元元と復元先には異なるパスを指定してください。")
    _require_target_absent(target)
    if source.is_symlink() or not source.is_file():
        raise RestoreError("復元元には通常のバックアップファイルを指定してください。")
    if any(os.path.lexists(sidecar) for sidecar in _sidecars(source)):
        raise RestoreError("復元元にWAL・SHM・journalがあります。閉じたバックアップを指定してください。")
    source = source.resolve(strict=True)
    # Resolve the existing parent only; never follow a final target symlink.
    parent = target.parent.resolve(strict=True)
    if not parent.is_dir():
        raise RestoreError("復元先の親ディレクトリが存在しません。")
    target = parent / target.name
    _require_target_absent(target)
    schema._require_offline_rollback_file(source)
    return _copy_to_unused_path(source, target)


def _copy_to_unused_path(source, target):
    # An exclusive staging directory keeps partial files out of the final path.
    # It also lets copy_snapshot exclusively create its own SQLite destination.
    staging_directory = tempfile.TemporaryDirectory(prefix=".inventory-restore-", dir=target.parent)
    committed = False
    try:
        staged = Path(staging_directory.name) / "database.partial"
        with closing(schema._connect(source, "ro")) as connection:
            try:
                connection.execute("BEGIN")
                expected = backup.snapshot_connection(connection)
                backup.copy_snapshot(connection, staged)
                actual = backup.validate_database(staged)
                if actual != expected:
                    raise RestoreError("復元前後の商品・在庫・履歴が一致しません。")
            finally:
                connection.rollback()
        # Recheck after all potentially slow copying and validation work.
        _publish_no_replace(staged, target)
        committed = True
    finally:
        try:
            staging_directory.cleanup()
        except OSError as exc:
            print(f"復元{'成功・清掃警告' if committed else '前の清掃警告'}: {staging_directory.name}: {exc}", file=sys.stderr)
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description="検証済みバックアップを新しいDBへ復元します")
    parser.add_argument("--source", required=True,
                        help="復元元バックアップの絶対パス")
    parser.add_argument("--target", required=True,
                        help="未使用の復元先DBの絶対パス")
    arguments = parser.parse_args(argv)
    try:
        restored = restore_database(arguments.source, arguments.target)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"復元できませんでした: {schema.database_error_message(exc)}", file=sys.stderr)
        return 1
    print(f"復元しました: {restored}")
    return 0
