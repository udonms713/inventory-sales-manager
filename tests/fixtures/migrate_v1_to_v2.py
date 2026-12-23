"""Explicit procurement migration for an existing v1 database."""

from contextlib import closing
from itertools import zip_longest
import os
from pathlib import Path
import sqlite3

import backup
import procurement_schema
import schema
from restore_backup import (
    RestoreError, _absolute_path, _copy_to_unused_path, _require_target_absent, _sidecars,
)


def _validate_v1_data(connection: sqlite3.Connection) -> None:
    # Diagnose receipt-level failures before integrity_check can report a
    # generic v1 CHECK violation. Never include supplier names in the error.
    invalid = connection.execute(f"""
        SELECT id, problem FROM (
            SELECT id, CASE
                WHEN id <= 0 THEN 'IDは正の整数が必要です。'
                WHEN supplier IS NOT NULL AND NOT ({procurement_schema._text_check('supplier', 100)})
                    THEN '仕入先名は前後の空白とNULのない1〜100文字の文字列が必要です。'
                WHEN purchase_total_yen IS NOT NULL AND (
                    typeof(purchase_total_yen) != 'integer' OR purchase_total_yen NOT BETWEEN 0 AND ?)
                    THEN '仕入金額が整数の許容範囲外です。'
                WHEN typeof(business_date) != 'text' OR length(business_date) = 0
                    THEN '業務日付が不正です。'
                WHEN typeof(recorded_at) != 'text' OR length(recorded_at) = 0
                    THEN '記録日時が不正です。'
            END AS problem
            FROM stock_movements WHERE kind = 'receipt'
        ) WHERE problem IS NOT NULL ORDER BY id LIMIT 1
    """, (procurement_schema.MAX_PURCHASE_TOTAL_YEN,)).fetchone()
    if invalid is not None:
        raise schema.SchemaError(f"入荷ID {invalid[0]}: {invalid[1]}")

    foreign_key = connection.execute("PRAGMA foreign_key_check").fetchone()
    if foreign_key is not None:
        table, rowid, _, _ = foreign_key
        raise schema.SchemaError(f"{table}の行ID {rowid}: 外部キー参照が不正です。")
    reversal = connection.execute("""
        SELECT r.id, m.id, m.kind FROM stock_movements r
        JOIN stock_movements m ON m.id = r.reversal_of_id
        WHERE r.kind = 'reversal' AND (
            m.kind NOT IN ('receipt', 'shipment') OR m.id >= r.id
            OR r.quantity_delta != -m.quantity_delta)
        ORDER BY r.id LIMIT 1
    """).fetchone()
    if reversal is not None:
        kind = "入荷" if reversal[2] == "receipt" else "履歴"
        raise schema.SchemaError(f"取消ID {reversal[0]}: 取消元の{kind}ID {reversal[1]}との対応が不正です。")


def _add_procurement(connection: sqlite3.Connection) -> None:
    definitions = dict(procurement_schema.definitions())
    guard = definitions.pop("receipt_procurement_guard_insert")
    for statement in definitions.values():
        connection.execute(statement)
    connection.execute("""
        INSERT INTO suppliers (name)
        SELECT DISTINCT supplier FROM stock_movements
        WHERE kind = 'receipt' AND supplier IS NOT NULL ORDER BY supplier
    """)
    connection.execute("""
        INSERT INTO receipt_procurement_revisions
            (receipt_movement_id, revision_no, supplier_id, supplier_name_snapshot,
             purchase_total_yen, reason, business_date, recorded_at)
        SELECT m.id, 0, s.id, m.supplier, m.purchase_total_yen, NULL, m.business_date, m.recorded_at
        FROM stock_movements m LEFT JOIN suppliers s ON s.name = m.supplier
        WHERE m.kind = 'receipt'
    """)
    # Historical revision 0 includes cancelled receipts. Install the ordinary
    # insert guard before commit, with its cancellation rule intact.
    connection.execute(guard)


def _verify_migration(connection: sqlite3.Connection, saved: sqlite3.Connection) -> None:
    schema._validate_v2_schema(connection)
    procurement_names = {name for name, _ in procurement_schema.definitions()}
    existing_objects = [obj for obj in schema._objects(connection) if obj[1] not in procurement_names]
    if existing_objects != schema._objects(saved):
        raise schema.SchemaError("移行前後で既存DDLが一致しません。")
    for table in ("products", "product_revisions", "stock_movements", "sqlite_sequence"):
        before = saved.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid")
        scope = "WHERE name IS NOT 'suppliers'" if table == "sqlite_sequence" else ""
        after = connection.execute(f"SELECT rowid, * FROM {table} {scope} ORDER BY rowid")
        if any(old != new for old, new in zip_longest(before, after)):
            raise schema.SchemaError(f"移行前後で{table}の既存行が一致しません。")

    expected = connection.execute("""
        SELECT id, 0, supplier, supplier, purchase_total_yen, NULL, business_date, recorded_at
        FROM stock_movements WHERE kind = 'receipt' ORDER BY id
    """)
    actual = connection.execute("""
        SELECT r.receipt_movement_id, r.revision_no, s.name, r.supplier_name_snapshot,
               r.purchase_total_yen, r.reason, r.business_date, r.recorded_at
        FROM receipt_procurement_revisions r
        LEFT JOIN suppliers s ON s.id = r.supplier_id AND s.is_active = 1
        ORDER BY r.receipt_movement_id, r.revision_no
    """)
    for receipt, revision in zip_longest(expected, actual):
        # sqlite3.Row equality also compares column names.
        if receipt is None or revision is None or tuple(receipt) != tuple(revision):
            receipt_id = (receipt if receipt is not None else revision)[0]
            raise schema.SchemaError(f"入荷ID {receipt_id}: 第0版が元の入荷と一致しません。")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise schema.SchemaError("移行後の外部キー整合性検査に失敗しました。")
    schema._integrity_check(connection)


def migrate_v1_to_v2(db_path: str | Path, backup_path: str | Path) -> None:
    """Migrate v1 in place after a verified copy to a new, absolute backup path.

    Close application connections before calling.
    """
    source = _absolute_path(db_path, "移行元DB")
    destination = _absolute_path(backup_path, "移行前バックアップ先")
    if source.is_symlink() or not source.is_file():
        raise schema.SchemaError("移行元には通常のDBファイルを指定してください。")
    source = source.resolve(strict=True)
    destination = destination.parent.resolve(strict=True) / destination.name
    reserved = (source, *_sidecars(source))
    if os.path.normcase(str(destination)) in {os.path.normcase(str(path)) for path in reserved}:
        raise RestoreError("移行元DB本体・付随ファイルと異なるバックアップ先を指定してください。")
    _require_target_absent(destination)
    identity = backup._single_link_database(source)

    # A read-only probe fails if SQLite would need to recover a hot journal.
    with closing(schema._connect(source, "ro")) as inspection:
        schema._version(inspection)

    with closing(schema._connect(source, "rw")) as connection, connection:
        # Allow the separate read-only copy and exclude other writers until commit.
        connection.execute("BEGIN IMMEDIATE")
        backup._single_link_database(source, identity)
        version = schema._version(connection)
        if version == schema.V2_SCHEMA_VERSION:
            raise schema.SchemaError("このDBはv2へ移行済みです。")
        if version != schema.SCHEMA_VERSION:
            raise schema.UnsupportedSchemaError(f"移行対象外のDBバージョンです: {version}")
        schema._classify(connection)
        _validate_v1_data(connection)
        procurement_names = {name for name, _ in procurement_schema.definitions()}
        conflicts = [name for _, name, _, _ in schema._objects(connection)
                     if name.translate(schema._SQL_CASE) in procurement_names]
        if conflicts:
            raise schema.SchemaError(f"v2の必須オブジェクトと名前が衝突しています（{', '.join(conflicts)}）。")
        # Reuse the verified, no-replace SQLite copy to keep the backup at v1.
        saved_path = _copy_to_unused_path(source, destination)
        with closing(schema._connect(saved_path, "ro")) as saved:
            saved.execute("BEGIN")
            _add_procurement(connection)
            _verify_migration(connection, saved)
        connection.execute(f"PRAGMA main.user_version = {schema.V2_SCHEMA_VERSION}")
