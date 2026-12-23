"""明示的に作成・移行したv2 DBの入荷・仕入情報API。"""

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from inventory import ConflictError, InventoryStore, Product, ValidationError, _database_errors, _integer
from procurement_schema import MAX_PURCHASE_TOTAL_YEN, _LINE_BREAKS
import schema
from suppliers import _supplier_id


def _require_v2(connection) -> None:
    if schema.validate_schema(connection) not in (schema.V2_SCHEMA_VERSION, schema.V3_SCHEMA_VERSION,
                                                 schema.V4_SCHEMA_VERSION):
        raise schema.UnsupportedSchemaError("仕入情報にはv2 DBが必要です。v3 DBも利用できます。")


def _validate_purchase_total_yen(value) -> None:
    if value is not None and (type(value) is not int or not 0 <= value <= MAX_PURCHASE_TOTAL_YEN):
        raise ValidationError("税込仕入合計金額は0〜9,999,999円の整数で指定してください。")


_UNCHANGED = object()


@dataclass(frozen=True)
class ProcurementRevision:
    receipt_movement_id: int
    revision_no: int
    supplier_id: int | None
    supplier_name_snapshot: str | None
    purchase_total_yen: int | None
    reason: str | None
    business_date: str
    recorded_at: str


class ReceiptProcurementReader:
    """既存v2 DBをmode=roで開き、保存済みの仕入情報だけを参照する。"""

    close = InventoryStore.close

    @_database_errors
    def __init__(self, db_path: str | Path):
        connection = schema._connect(Path(db_path), "ro")
        try:
            _require_v2(connection)
        except Exception:
            connection.close()
            raise
        self._connection = connection

    @_database_errors
    def get_procurement(self, receipt_id: str | int) -> ProcurementRevision:
        receipt_id = _integer(receipt_id, "入荷ID", 1)
        row = self._connection.execute("""
            SELECT * FROM receipt_procurement_revisions
            WHERE receipt_movement_id = ? ORDER BY revision_no DESC LIMIT 1
        """, (receipt_id,)).fetchone()
        if row is None:
            raise ValidationError("入荷が見つかりません。")
        return ProcurementRevision(**dict(row))

    @_database_errors
    def list_procurement_history(self, receipt_id: str | int) -> list[ProcurementRevision]:
        receipt_id = _integer(receipt_id, "入荷ID", 1)
        rows = self._connection.execute("""
            SELECT * FROM receipt_procurement_revisions
            WHERE receipt_movement_id = ? ORDER BY revision_no
        """, (receipt_id,)).fetchall()
        if not rows:
            raise ValidationError("入荷が見つかりません。")
        return [ProcurementRevision(**dict(row)) for row in rows]


class ReceiptStore:
    """既存の入荷処理を使い、マスタの仕入先と今回の税込合計金額を保存する。"""

    # 入荷に必要な既存処理だけを共有する。
    close = InventoryStore.close
    _product = staticmethod(InventoryStore._product)
    get_product = InventoryStore.get_product
    _require_active = staticmethod(InventoryStore._require_active)
    _record_movement = InventoryStore._record_movement
    _receive = InventoryStore._receive
    _history_write = InventoryStore._history_write
    _get_procurement = ReceiptProcurementReader.get_procurement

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
        self._schema_version = schema._version(connection)

    @_database_errors
    def receive(self, code: str, cases: str | int = "", bottles: str | int = "", *,
                expected_case_size: int | None = None,
                supplier_id: str | int | None = None,
                purchase_total_yen: int | None = None) -> Product:
        """未指定はNULL。金額は数量を掛けず、0〜9,999,999円の整数のみ受け付ける。"""
        if supplier_id is not None:
            supplier_id = _supplier_id(supplier_id)
        _validate_purchase_total_yen(purchase_total_yen)
        return self._receive(code, cases, bottles, expected_case_size=expected_case_size,
                             supplier_id=supplier_id, purchase_total_yen=purchase_total_yen)

    @_database_errors
    def revise_procurement(self, receipt_id: str | int, *, expected_revision_no: int,
                           supplier_id=_UNCHANGED, purchase_total_yen=_UNCHANGED,
                           reason: str | None = None) -> ProcurementRevision:
        """省略した項目は維持し、Noneは解除する。同値なら現在版を返す。

        理由の要否・過去の入力履歴・保存形式は既存DB制約で検証し、
        制約違反はValidationError、古い期待版番号はConflictErrorで返す。
        """
        receipt_id = _integer(receipt_id, "入荷ID", 1)
        expected_revision_no = _integer(expected_revision_no, "確認時の版番号")
        if supplier_id is not _UNCHANGED and supplier_id is not None:
            supplier_id = _supplier_id(supplier_id)
        if purchase_total_yen is not _UNCHANGED:
            _validate_purchase_total_yen(purchase_total_yen)
        with self._history_write():
            target = self._connection.execute("""
                SELECT kind, (SELECT id FROM stock_movements WHERE reversal_of_id = m.id) AS reversal_id
                FROM stock_movements m WHERE id = ?
            """, (receipt_id,)).fetchone()
            if target is None or target["kind"] != "receipt":
                raise ValidationError("入荷が見つかりません。")
            if target["reversal_id"] is not None:
                raise ValidationError("取消済みの入荷は訂正できません。")
            current = self._get_procurement(receipt_id)
            if current.revision_no != expected_revision_no:
                raise ConflictError("仕入情報が更新されています。最新の版を確認してください。")
            if supplier_id is _UNCHANGED:
                supplier_id = current.supplier_id
            if purchase_total_yen is _UNCHANGED:
                purchase_total_yen = current.purchase_total_yen
            if (supplier_id, purchase_total_yen) == (current.supplier_id, current.purchase_total_yen):
                return current
            name = current.supplier_name_snapshot
            if supplier_id != current.supplier_id:
                name = None
                if supplier_id is not None:
                    supplier = self._connection.execute(
                        "SELECT name FROM suppliers WHERE id = ? AND is_active = 1", (supplier_id,),
                    ).fetchone()
                    if supplier is None:
                        raise ValidationError("有効な仕入先が見つかりません。")
                    name = supplier["name"]
            if reason is not None:
                if not isinstance(reason, str) or any(chr(code) in reason for code in _LINE_BREAKS):
                    raise ValidationError("訂正理由は改行を含まない文字列で指定してください。")
                reason = reason.strip() or None
            timestamps = schema.current_timestamps()
            try:
                self._connection.execute("""
                    INSERT INTO receipt_procurement_revisions
                        (receipt_movement_id, revision_no, supplier_id, supplier_name_snapshot,
                         purchase_total_yen, reason, business_date, recorded_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (receipt_id, current.revision_no + 1, supplier_id, name,
                      purchase_total_yen, reason, *timestamps))
            except sqlite3.IntegrityError as exc:
                raise ValidationError(str(exc)) from exc
            updated = self._get_procurement(receipt_id)
        return updated
