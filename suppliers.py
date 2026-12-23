"""明示的に作成・移行したv2 DBの仕入先マスタ操作。"""

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from inventory import MAX_INTEGER, ValidationError, _database_errors, _integer, _required_text
import schema


@dataclass(frozen=True)
class Supplier:
    id: int
    name: str
    is_active: bool


def _supplier_name(value: str) -> str:
    name = _required_text(value, "仕入先名")
    if len(name) > 100 or "\0" in name:
        raise ValidationError("仕入先名はNULを含まない1〜100文字で入力してください。")
    return name


def _supplier_id(value: str | int) -> int:
    try:
        return _integer(value, "仕入先ID", 1)
    except ValidationError as exc:
        raise ValidationError(f"仕入先IDは1〜{MAX_INTEGER}の整数で指定してください。") from exc


def _require_v2(connection: sqlite3.Connection) -> None:
    if schema.validate_schema(connection) not in (schema.V2_SCHEMA_VERSION, schema.V3_SCHEMA_VERSION,
                                                 schema.V4_SCHEMA_VERSION):
        raise schema.UnsupportedSchemaError("仕入先マスタにはv2 DBが必要です。v3 DBも利用できます。")


class SupplierStore:
    """既存v2 DBへの1接続を所有し、各変更を単一トランザクションで保存する。"""

    @_database_errors
    def __init__(self, db_path: str | Path):
        path = Path(db_path).resolve()
        with closing(schema._connect(path, "ro")) as inspection:
            _require_v2(inspection)
        connection = schema._connect(path, "rw")
        try:
            _require_v2(connection)
        except Exception:
            connection.close()
            raise
        self._connection = connection

    def close(self) -> None:
        self._connection.close()

    def _get_supplier(self, supplier_id: int) -> Supplier:
        row = self._connection.execute(
            "SELECT id, name, is_active FROM suppliers WHERE id = ?", (supplier_id,),
        ).fetchone()
        if row is None:
            raise ValidationError("仕入先が見つかりません。")
        return Supplier(row["id"], row["name"], bool(row["is_active"]))

    def _check_name_available(self, name: str) -> None:
        if self._connection.execute(
            "SELECT 1 FROM suppliers WHERE name = ?", (name,),
        ).fetchone() is not None:
            raise ValidationError("仕入先名が重複しています。別の名前を入力してください。")

    @_database_errors
    def add_supplier(self, name: str) -> Supplier:
        name = _supplier_name(name)
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._check_name_available(name)
            cursor = self._connection.execute("INSERT INTO suppliers (name) VALUES (?)", (name,))
        return Supplier(cursor.lastrowid, name, True)

    @_database_errors
    def list_suppliers(self, *, include_inactive: bool = False) -> list[Supplier]:
        """既定は有効のみ。名前のBINARY順、ID順で返す。"""
        if type(include_inactive) is not bool:
            raise ValidationError("無効仕入先を含むかどうかは真偽値で指定してください。")
        rows = self._connection.execute(
            """SELECT id, name, is_active FROM suppliers
               WHERE is_active = 1 OR ? ORDER BY name COLLATE BINARY, id""",
            (include_inactive,),
        ).fetchall()
        return [Supplier(row["id"], row["name"], bool(row["is_active"])) for row in rows]

    @_database_errors
    def rename_supplier(self, supplier_id: str | int, name: str) -> Supplier:
        supplier_id = _supplier_id(supplier_id)
        name = _supplier_name(name)
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            supplier = self._get_supplier(supplier_id)
            if supplier.name != name:
                self._check_name_available(name)
                self._connection.execute(
                    "UPDATE suppliers SET name = ? WHERE id = ?", (name, supplier_id),
                )
        return Supplier(supplier.id, name, supplier.is_active)

    @_database_errors
    def _set_active(self, supplier_id: str | int, is_active: bool) -> Supplier:
        supplier_id = _supplier_id(supplier_id)
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            supplier = self._get_supplier(supplier_id)
            if supplier.is_active != is_active:
                self._connection.execute(
                    "UPDATE suppliers SET is_active = ? WHERE id = ?", (is_active, supplier_id),
                )
        return Supplier(supplier.id, supplier.name, is_active)

    def deactivate_supplier(self, supplier_id: str | int) -> Supplier:
        return self._set_active(supplier_id, False)

    def reactivate_supplier(self, supplier_id: str | int) -> Supplier:
        return self._set_active(supplier_id, True)
