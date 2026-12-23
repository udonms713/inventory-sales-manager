"""Explicit v3 -> new v4 file migration. The source is opened read-only only."""

import argparse
from collections import Counter
from contextlib import closing
from itertools import zip_longest
import json
import os
from pathlib import Path
import tempfile

import backup
import schema
from restore_backup import _absolute_path, _publish_no_replace, _require_target_absent, _sidecars


TABLES = ("products", "suppliers", "product_revisions", "stock_movements",
          "receipt_procurement_revisions", "shipment_revisions")


def _order(connection, table):
    if table == "sqlite_sequence":
        return '"name"'
    columns = connection.execute(f"PRAGMA table_info({backup._quote(table)})").fetchall()
    return ", ".join(backup._quote(row[1]) for row in sorted(columns, key=lambda row: row[5]) if row[5])


def _extra_definitions(source):
    required = dict(schema.schema_definitions(schema.V3_SCHEMA_VERSION))
    reserved = dict(schema.schema_definitions(schema.V4_SCHEMA_VERSION)).keys() - required.keys()
    extras = []
    for kind, name, table, sql in schema._objects(source):
        if name.translate(schema._SQL_CASE) in required:
            continue
        if name.translate(schema._SQL_CASE) in reserved:
            raise schema.SchemaError(f"追加オブジェクト {name} がv4の必須名と衝突しています。")
        if kind == "view":
            tokens = schema._sql_tokens(sql)
            # Preserve explicit, non-volatile views. Reject ambiguous expansion,
            # natural joins and expressions/subqueries needing semantic rewrites.
            if any(token in tokens for token in (
                    "*", "natural", "(", ")", "current_timestamp", "current_date", "current_time")):
                raise schema.SchemaError(f"追加ビュー {name} を安全に保持できないため移行を拒否します。")
        elif kind != "index" or table.translate(schema._SQL_CASE) not in schema._V1_TABLES:
            raise schema.SchemaError(f"追加オブジェクト {name} は移行対象外です。")
        extras.append((kind, name, sql))
    return extras


def _view_rows(connection, name):
    cursor = connection.execute(f"SELECT * FROM {backup._quote(name)}")
    columns = tuple(item[0] for item in cursor.description)
    rows = Counter(json.dumps(list(row), ensure_ascii=False, default=backup._json_value) for row in cursor)
    return columns, rows


def _copy_data(source, target):
    definitions = list(schema.schema_definitions(schema.V4_SCHEMA_VERSION))
    triggers = []
    for _, sql in definitions:
        if schema._sql_tokens(sql)[:2] == ("create", "trigger"):
            triggers.append(sql)
        else:
            target.execute(sql)
    for table in TABLES:
        columns = source.execute(f"PRAGMA table_info({backup._quote(table)})").fetchall()
        names = ", ".join(backup._quote(row[1]) for row in columns)
        rows = source.execute(f"SELECT {names} FROM {backup._quote(table)} ORDER BY {_order(source, table)}")
        target.executemany(f"INSERT INTO {backup._quote(table)} ({names}) VALUES "
                           f"({','.join('?' for _ in columns)})", rows)
    for name, sequence in source.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name"):
        cursor = target.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (sequence, name))
        if cursor.rowcount == 0:
            target.execute("INSERT INTO sqlite_sequence(name, seq) VALUES (?, ?)", (name, sequence))
    for sql in triggers:
        target.execute(sql)


def _verify_migration(source, target, extras):
    schema.validate_schema(target)
    schema._integrity_check(target)
    schema.validate_lifecycle_history(target)
    for table in (*TABLES, "sqlite_sequence"):
        columns = source.execute(f"PRAGMA table_info({backup._quote(table)})").fetchall()
        names = ", ".join(backup._quote(row[1]) for row in columns)
        query = f"SELECT {names} FROM {backup._quote(table)} ORDER BY {_order(source, table)}"
        for old, new in zip_longest(source.execute(query), target.execute(query)):
            if old is None or new is None or tuple(old) != tuple(new):
                raise schema.SchemaError(f"移行前後で{table}の旧列・行・IDが一致しません。")
    for table in ("products", "product_revisions"):
        if target.execute(f"SELECT 1 FROM {table} WHERE is_active IS NOT 1").fetchone():
            raise schema.SchemaError("既存商品と既存商品履歴の有効状態が一致しません。")
    actual = {name: sql for _, name, _, sql in schema._objects(target)}
    for kind, name, sql in extras:
        if schema._sql_tokens(actual.get(name, "")) != schema._sql_tokens(sql):
            raise schema.SchemaError(f"追加オブジェクト {name} の定義が一致しません。")
        if kind == "view" and _view_rows(source, name) != _view_rows(target, name):
            raise schema.SchemaError(f"追加ビュー {name} の列または結果が一致しません。")


def migrate_v3_to_v4(source_path: str | Path, target_path: str | Path) -> Path:
    """Keep v3 untouched, verify a private v4, then publish without replacement."""
    source_path = _absolute_path(source_path, "移行元DB")
    target_path = _absolute_path(target_path, "v4移行先DB")
    if source_path.is_symlink() or not source_path.is_file():
        raise schema.SchemaError("移行元には通常のv3 DBファイルを指定してください。")
    source_path = source_path.resolve(strict=True)
    target_path = backup._plain_path(target_path)
    if os.path.normcase(str(target_path)) in {
            os.path.normcase(str(path)) for path in (source_path, *_sidecars(source_path))}:
        raise schema.SchemaError("移行先は元DB・付随ファイルと異なる未使用パスにしてください。")
    _require_target_absent(target_path)
    identity = backup._single_link_database(source_path)
    schema._require_offline_rollback_file(source_path)
    digest = backup.file_sha256(source_path)
    with closing(schema._connect(source_path, "ro")) as source:
        source.execute("BEGIN")
        if schema.validate_schema(source) != schema.V3_SCHEMA_VERSION:
            raise schema.UnsupportedSchemaError("正規v3 DBだけを新しいv4へ移行できます。")
        schema._integrity_check(source)
        schema.validate_lifecycle_history(source)
        extras = _extra_definitions(source)
        directory = tempfile.TemporaryDirectory(prefix=".v4-migration-", dir=target_path.parent)
        published = False
        try:
            staged = Path(directory.name) / "v4.partial"
            with staged.open("xb"):
                pass
            with closing(schema._connect(staged, "rw")) as target, target:
                target.execute("BEGIN IMMEDIATE")
                _copy_data(source, target)
                for _, _, sql in extras:
                    target.execute(sql)
                target.execute(f"PRAGMA user_version = {schema.V4_SCHEMA_VERSION}")
                _verify_migration(source, target, extras)
            # Independent connection also verifies the committed destination.
            backup.validate_database(staged)
            schema._require_offline_rollback_file(source_path)
            backup._single_link_database(source_path, identity)
            if backup.file_sha256(source_path) != digest:
                raise schema.SchemaError("移行中に元DBが変更されました。公開を中止します。")
            _publish_no_replace(staged, target_path)
            published = True
        finally:
            try:
                directory.cleanup()
            except OSError:
                if not published:
                    raise
                # A published, verified database remains successful, as in restore.
                print("v4移行は完了しましたが、今回の一時領域の清掃を確認できません。")
    return target_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="元v3 DBを保持して未使用パスへv4を明示生成")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    arguments = parser.parse_args(argv)
    migrate_v3_to_v4(arguments.source, arguments.target)
    return 0
