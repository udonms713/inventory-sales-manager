"""Explicit, backed-up v2 -> v3 migration. Normal startup never calls this."""

import argparse
from contextlib import closing
from itertools import zip_longest
import os
from pathlib import Path

import backup
import schema
from restore_backup import (
    RestoreError, _absolute_path, _copy_to_unused_path, _require_target_absent, _sidecars,
)


def _add_sales(connection):
    for table in ("products", "product_revisions"):
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {schema.SALE_PRICE_COLUMN}")
    for _, statement in schema._sales_definitions():
        connection.execute(statement)


def _verify_migration(connection, saved):
    schema._validate_v3_schema(connection)
    additions = {name for name, _ in schema._sales_definitions()}
    changed = {"products", "product_revisions"}
    before_objects = [obj for obj in schema._objects(saved) if obj[1].translate(schema._SQL_CASE) not in changed]
    after_objects = [obj for obj in schema._objects(connection)
                     if obj[1].translate(schema._SQL_CASE) not in changed | additions]
    if before_objects != after_objects:
        raise schema.SchemaError("移行前後で既存DDLが一致しません。")
    tables = [name for kind, name, _, _ in schema._objects(saved) if kind == "table"]
    tables.append("sqlite_sequence")
    for table in tables:
        columns = saved.execute(f"PRAGMA main.table_info({backup._quote(table)})").fetchall()
        names = ", ".join(backup._quote(row[1]) for row in columns)
        keys = [row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5]]
        order = ", ".join(backup._quote(key) for key in keys) if keys else "rowid"
        query = f"SELECT {names} FROM {backup._quote(table)} ORDER BY {order}"
        if any(old is None or new is None or tuple(old) != tuple(new)
               for old, new in zip_longest(saved.execute(query), connection.execute(query))):
            raise schema.SchemaError(f"移行前後で{table}の既存行が一致しません。")
    for table in changed:
        if connection.execute(f"SELECT 1 FROM {table} WHERE sale_unit_price_yen IS NOT NULL").fetchone():
            raise schema.SchemaError("移行時の販売単価は未設定である必要があります。")
    if connection.execute("SELECT 1 FROM shipment_revisions").fetchone():
        raise schema.SchemaError("旧出荷の区分を自動生成してはいけません。")
    backup.snapshot_connection(connection)


def migrate_v2_to_v3(db_path: str | Path, backup_path: str | Path) -> None:
    """Close application connections first; use a new absolute backup destination."""
    source = _absolute_path(db_path, "移行元DB")
    destination = _absolute_path(backup_path, "移行前バックアップ先")
    if source.is_symlink() or not source.is_file():
        raise schema.SchemaError("移行元には通常のDBファイルを指定してください。")
    source = source.resolve(strict=True)
    destination = destination.parent.resolve(strict=True) / destination.name
    if os.path.normcase(str(destination)) in {
            os.path.normcase(str(path)) for path in (source, *_sidecars(source))}:
        raise RestoreError("移行元DB本体・付随ファイルと異なるバックアップ先を指定してください。")
    _require_target_absent(destination)
    identity = backup._single_link_database(source)
    with closing(schema._connect(source, "ro")) as inspection:
        schema._version(inspection)
    with closing(schema._connect(source, "rw")) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        backup._single_link_database(source, identity)
        if schema.validate_schema(connection) != schema.V2_SCHEMA_VERSION:
            raise schema.UnsupportedSchemaError("v2 DBだけをv3へ明示移行できます。")
        saved_path = _copy_to_unused_path(source, destination)
        with closing(schema._connect(saved_path, "ro")) as saved:
            saved.execute("BEGIN")
            _add_sales(connection)
            connection.execute(f"PRAGMA main.user_version = {schema.V3_SCHEMA_VERSION}")
            _verify_migration(connection, saved)


def main(argv=None):
    parser = argparse.ArgumentParser(description="終了済みのv2 DBをバックアップしてv3へ移行")
    parser.add_argument("--db-path", required=True, type=Path)
    parser.add_argument("--backup-path", required=True, type=Path)
    args = parser.parse_args(argv)
    migrate_v2_to_v3(args.db_path, args.backup_path)
    return 0
