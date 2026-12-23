"""商品データ、入力検証、在庫操作。GUIには依存しない。"""

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from functools import wraps
from pathlib import Path
import re
import sqlite3
import unicodedata

import schema
from schema import MigrationRequiredError, UnsupportedSchemaError, migrate_database


MAX_INTEGER = 2**63 - 1
MAX_PRODUCT_CODE_LENGTH = 6
ADJUSTMENT_REASONS = {
    "INVENTORY_COUNT": "棚卸差異",
    "DAMAGE": "破損",
    "DISPOSAL": "廃棄",
    "OTHER": "その他",
}
MOVEMENT_KINDS = frozenset({"opening", "receipt", "shipment", "adjustment", "reversal"})
# v4 の保存コードは固定。補充は在庫を減らし、売上には含めない。
SHIPMENT_KINDS = {"SALE": "販売", "VENDING_RESTOCK": "補充用出荷（非販売）", "OTHER": "その他"}
_UNCHANGED = object()
CANCELLATION_REASONS = {
    "NOT_FOUND": "履歴が存在しません。",
    "ALREADY_CANCELLED": "すでに取消済みです。",
    "OPENING": "初期在庫履歴は取り消せません。",
    "REVERSAL": "取消履歴は取り消せません。",
    "UNSUPPORTED_KIND": "対象外の履歴種別です。",
    "NEGATIVE_STOCK": "取消すると負在庫になります。",
    "INTEGER_OVERFLOW": "取消すると在庫の整数上限を超えます。",
    "PENDING_MOVEMENTS": "初期在庫より後に未取消の在庫変更履歴があります。先にそれらを正式に取り消してください。",
}


class ValidationError(ValueError):
    """入力または在庫の条件に合わない操作。"""


class ConflictError(ValidationError):
    """画面に読み込んだ商品情報が別の接続で変更された。"""


class CancellationError(ValidationError):
    """取消拒否の理由を機械判定可能なコードでも返す。"""

    def __init__(self, reason_code: str):
        self.reason_code = reason_code
        super().__init__(CANCELLATION_REASONS[reason_code])


@dataclass(frozen=True)
class CancellationCheck:
    can_cancel: bool
    reason_code: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class DeletionCheck:
    can_delete: bool
    reason: str | None = None


@dataclass(frozen=True)
class ProductSnapshot:
    name: str
    case_size: int
    reorder_point: int
    sale_unit_price_yen: int | None = None
    is_active: bool | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class ProductHistory:
    id: int
    product_code: str
    operation: str
    business_date: str
    recorded_at: str
    before: ProductSnapshot | None
    after: ProductSnapshot


@dataclass(frozen=True)
class StockMovement:
    id: int
    product_code: str
    product_revision_id: int
    kind: str
    quantity_delta: int
    business_date: str
    recorded_at: str
    name: str
    receive_cases: int | None
    receive_bottles: int | None
    case_size_at_receipt: int | None
    reversal_of_id: int | None
    reversal_id: int | None
    reason: str | None
    reversal_of_kind: str | None = field(default=None, kw_only=True)
    shipment_kind: str | None = field(default=None, kw_only=True)
    sale_unit_price_yen: int | None = field(default=None, kw_only=True)
    shipment_revision_no: int | None = field(default=None, kw_only=True)
    other_reason: str | None = field(default=None, kw_only=True)

    @property
    def is_cancelled(self) -> bool:
        return self.reversal_id is not None


@dataclass(frozen=True)
class StockMovementDetail(StockMovement):
    stock_before: int
    stock_after: int


@dataclass(frozen=True)
class HistoryCursor:
    source: str
    before_id: int | str | None
    product_code: str | None = None
    kind: str | None = None
    date_start: str | None = None
    date_end: str | None = None
    exclude_reversals: bool = field(default=False, kw_only=True)
    pending_sales_only: bool = field(default=False, kw_only=True)
    shipment_kind: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class HistoryPage:
    items: tuple[ProductHistory | StockMovement, ...]
    next_cursor: HistoryCursor | None


@dataclass(frozen=True)
class Product:
    code: str
    name: str
    case_size: int
    reorder_point: int
    stock: int
    sale_unit_price_yen: int | None = None
    is_active: bool = field(default=True, kw_only=True)

    @property
    def needs_reorder(self) -> bool:
        return self.stock <= self.reorder_point


CSV_COLUMNS = ("商品コード", "商品名", "ケース入数", "発注点", "初期在庫数")
SALE_PRICE_CSV_COLUMN = "販売単価（税込円/個）"
PRICED_CSV_COLUMNS = (*CSV_COLUMNS, SALE_PRICE_CSV_COLUMN)
SALE_PRICE_UPDATE_COLUMNS = ("商品コード", SALE_PRICE_CSV_COLUMN, "処理")


class CsvImportError(ValidationError):
    def __init__(self, line_number: int, column: str, reason: str):
        super().__init__(f"{line_number}行目・{column}：{reason}")


@dataclass(frozen=True)
class InitialProduct:
    line_number: int
    code: str
    name: str
    case_size: int
    reorder_point: int
    stock: int
    sale_unit_price_yen: int | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class ProductImportResult:
    product_count: int
    total_stock: int


@dataclass(frozen=True)
class SalePriceUpdate:
    line_number: int
    code: str
    sale_unit_price_yen: int | None
    operation: str


@dataclass(frozen=True)
class SalePriceUpdatePreview:
    row: SalePriceUpdate
    product: Product
    revision_id: int

    @property
    def after_price(self):
        return self.product.sale_unit_price_yen if self.row.operation == "維持" else self.row.sale_unit_price_yen

    @property
    def changed(self):
        return self.after_price != self.product.sale_unit_price_yen


@dataclass(frozen=True)
class SalePriceUpdateResult:
    changed_count: int
    cleared_count: int
    unchanged_count: int


def validate_initial_products(rows) -> tuple[InitialProduct, ...]:
    validated = []
    codes = set()
    for row in rows:
        values = []
        for index, value in enumerate((row.code, row.name, row.case_size,
                                       row.reorder_point, row.stock)):
            try:
                if index == 0:
                    values.append(validate_new_product_code(value))
                elif index == 1:
                    values.append(_required_text(value, CSV_COLUMNS[index]))
                else:
                    values.append(_integer(value, CSV_COLUMNS[index], 1 if index == 2 else 0))
            except ValidationError as exc:
                raise CsvImportError(row.line_number, CSV_COLUMNS[index], str(exc)) from exc
        if values[0] in codes:
            raise CsvImportError(row.line_number, "商品コード", "CSV内で重複しています。")
        codes.add(values[0])
        try:
            price = sale_price(row.sale_unit_price_yen)
        except ValidationError as exc:
            raise CsvImportError(row.line_number, SALE_PRICE_CSV_COLUMN, str(exc)) from exc
        validated.append(InitialProduct(row.line_number, *values, sale_unit_price_yen=price))
    if not validated:
        raise CsvImportError(2, "データ", "登録する商品がありません。")
    return tuple(validated)


def _required_text(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{label}を入力してください。")
    return value.strip()


def validate_new_product_code(value: str) -> str:
    """新規保存の共通規則。既存商品の参照・更新には適用しない。"""
    if (not isinstance(value, str) or not 1 <= len(value) <= MAX_PRODUCT_CODE_LENGTH
            or re.fullmatch(r"[A-Za-z0-9]+", value) is None):
        raise ValidationError(
            f"商品コードは1～{MAX_PRODUCT_CODE_LENGTH}文字の半角英数字のみで入力してください"
            "（空白・記号は使用できません）。")
    return value


def adjustment_reason(reason_code, reason_text=None):
    """旧コードを保持し、明示されたその他の本文だけを検証・符号化する。"""
    if not isinstance(reason_code, str) or reason_code not in ADJUSTMENT_REASONS:
        raise ValidationError("調整理由は指定された理由コードから選択してください。")
    if reason_text is None:
        return reason_code
    if reason_code != "OTHER":
        raise ValidationError("自由記述は「その他」の理由だけに指定できます。")
    if not isinstance(reason_text, str) or any(
            unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp") for char in reason_text):
        raise ValidationError("その他の理由は改行・制御文字を含まない1行で入力してください。")
    text = reason_text.strip()
    if not text or len(text) > 200:
        raise ValidationError("その他の理由は1～200文字で入力してください。")
    return "OTHER:" + text


def _integer(value: str | int, label: str, minimum: int = 0,
             blank_zero: bool = False) -> int:
    if type(value) is int:
        number = value
    elif isinstance(value, str):
        value = value.strip()
        if blank_zero and value == "":
            return 0
        if re.fullmatch(r"[0-9]+", value) is None:
            raise ValidationError(f"{label}は{minimum}以上の半角整数で入力してください。")
        # 巨大な入力も、int変換の例外やSQLiteの桁あふれを起こす前に拒否する。
        digits = value.lstrip("0") or "0"
        limit = str(MAX_INTEGER)
        if len(digits) > len(limit) or (len(digits) == len(limit) and digits > limit):
            raise ValidationError("数量が大きすぎます")
        number = int(digits)
    else:
        raise ValidationError(f"{label}は{minimum}以上の半角整数で入力してください。")
    if number < minimum:
        raise ValidationError(f"{label}は{minimum}以上の半角整数で入力してください。")
    if number > MAX_INTEGER:
        raise ValidationError("数量が大きすぎます")
    return number


def _business_date(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise ValidationError("業務日付はYYYY-MM-DD形式で入力してください。")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError("業務日付が正しくありません。") from exc
    return value


def sale_price(value):
    """税込・1個当たり整数円。空欄と0円を区別し、GUI/APIで同じ検証を使う。"""
    if value is None or isinstance(value, str) and not value.strip():
        return None
    try:
        return _integer(value, "販売単価")
    except ValidationError as exc:
        raise ValidationError(f"販売単価は空欄、または0〜{MAX_INTEGER:,}円の半角整数で入力してください。") from exc


def validate_sale_price_updates(rows) -> tuple[SalePriceUpdate, ...]:
    """既存コードをそのまま照合し、単価と処理の組合せを全行検証する。"""
    validated, codes = [], set()
    for row in rows:
        if not isinstance(row, SalePriceUpdate):
            raise ValidationError("単価更新用のデータを指定してください。")
        try:
            code = _required_text(row.code, "商品コード")
            if code != row.code:
                raise ValidationError("商品コードの前後に空白は使用できません。")
        except ValidationError as exc:
            raise CsvImportError(row.line_number, "商品コード", str(exc)) from exc
        if code in codes:
            raise CsvImportError(row.line_number, "商品コード", "CSV内で重複しています。")
        codes.add(code)
        if row.operation not in ("設定", "維持", "未設定化"):
            raise CsvImportError(row.line_number, "処理", "設定・維持・未設定化のいずれかを指定してください。")
        try:
            price = sale_price(row.sale_unit_price_yen)
            if row.operation == "設定" and price is None:
                raise ValidationError("設定する販売単価を入力してください。")
            if row.operation != "設定" and price is not None:
                raise ValidationError("維持・未設定化の単価欄は空欄にしてください。")
        except ValidationError as exc:
            raise CsvImportError(row.line_number, SALE_PRICE_CSV_COLUMN, str(exc)) from exc
        validated.append(SalePriceUpdate(row.line_number, code, price, row.operation))
    if not validated:
        raise CsvImportError(2, "データ", "更新対象の商品がありません。")
    return tuple(validated)


def _history_filter(source: str, product_code: str | None, kind: str | None,
                    date_start: str | None, date_end: str | None,
                    limit: int, cursor: HistoryCursor | None, *,
                    exclude_reversals: bool | None = None,
                    pending_sales_only: bool | None = None,
                    shipment_kind: str | None = None) -> HistoryCursor:
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValidationError("取得件数は1以上200以下の整数にしてください。")
    if exclude_reversals is not None and type(exclude_reversals) is not bool:
        raise ValidationError("逆取引除外条件が正しくありません。")
    if pending_sales_only is not None and type(pending_sales_only) is not bool:
        raise ValidationError("未確定販売の条件が正しくありません。")
    if product_code is not None:
        product_code = _required_text(product_code, "商品コード")
    supplied = (product_code, kind, date_start, date_end)
    before_id = None
    if cursor is not None:
        if not isinstance(cursor, HistoryCursor) or cursor.source != source:
            raise ValidationError("履歴カーソルの種類が違います。")
        if type(cursor.exclude_reversals) is not bool:
            raise ValidationError("逆取引除外条件が正しくありません。")
        if exclude_reversals is not None and exclude_reversals != cursor.exclude_reversals:
            raise ValidationError("ページ間で絞り込み条件を変更できません。")
        exclude_reversals = cursor.exclude_reversals
        if type(cursor.pending_sales_only) is not bool or (
                pending_sales_only is not None and pending_sales_only != cursor.pending_sales_only):
            raise ValidationError("ページ間で未確定販売の条件を変更できません。")
        pending_sales_only = cursor.pending_sales_only
        before_id = cursor.before_id
        if isinstance(before_id, str):
            # Cursor text permits ASCII spaces only; Unicode whitespace is invalid.
            before_id = before_id.strip(" ")
            if re.fullmatch(r"[0-9]+", before_id) is None:
                raise ValidationError("履歴IDは1以上の半角整数で入力してください。")
        if before_id is not None:
            before_id = _integer(before_id, "履歴ID", 1)
        previous = (cursor.product_code, cursor.kind, cursor.date_start, cursor.date_end)
        if any(new is not None and new != old for new, old in zip(supplied, previous)):
            raise ValidationError("ページ間で絞り込み条件を変更できません。")
        product_code, kind, date_start, date_end = previous
    if product_code is not None:
        product_code = _required_text(product_code, "商品コード")
    if kind is not None and (not isinstance(kind, str) or kind not in MOVEMENT_KINDS):
        raise ValidationError("履歴種別が正しくありません。")
    if kind == "shipment":
        if cursor is not None:
            if shipment_kind is not None and shipment_kind != cursor.shipment_kind:
                raise ValidationError("ページ間で出荷区分の条件を変更できません。")
            shipment_kind = cursor.shipment_kind
        if shipment_kind is not None and (
                not isinstance(shipment_kind, str) or shipment_kind not in (*SHIPMENT_KINDS, "UNKNOWN")):
            raise ValidationError("出荷区分が正しくありません。")
    else:
        shipment_kind = None
    date_start, date_end = _business_date(date_start), _business_date(date_end)
    if date_start is not None and date_end is not None and date_start > date_end:
        raise ValidationError("業務日付の開始日は終了日以前にしてください。")
    if source == "product" and (exclude_reversals or pending_sales_only or any(
            value is not None for value in (kind, date_start, date_end))):
        raise ValidationError("商品履歴カーソルの条件が正しくありません。")
    return HistoryCursor(source, before_id,
                         product_code, kind, date_start, date_end,
                         exclude_reversals=bool(exclude_reversals),
                         pending_sales_only=bool(pending_sales_only), shipment_kind=shipment_kind)


def _database_errors(operation):
    @wraps(operation)
    def translated(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except sqlite3.Error as exc:
            error = schema._database_error(exc)
            if error is exc:
                raise
            raise error from exc
    return translated


_PRODUCT_HISTORY_SQL = """
    SELECT r.*, p.name AS before_name, p.case_size AS before_case_size,
           p.reorder_point AS before_reorder_point
    FROM product_revisions r
    LEFT JOIN product_revisions p ON p.id = (
        SELECT id FROM product_revisions
        WHERE product_code = r.product_code AND id < r.id ORDER BY id DESC LIMIT 1)
"""
_STOCK_HISTORY_SQL = """
    SELECT m.*, r.name, original.kind AS reversal_of_kind,
           (SELECT id FROM stock_movements WHERE reversal_of_id = m.id) AS reversal_id
    FROM stock_movements m
    JOIN product_revisions r ON r.id = m.product_revision_id
    LEFT JOIN stock_movements original ON original.id = m.reversal_of_id
"""
_SHIPMENT_JOIN = """
    LEFT JOIN shipment_revisions s ON s.shipment_movement_id = m.id AND s.revision_no = (
        SELECT MAX(revision_no) FROM shipment_revisions WHERE shipment_movement_id = m.id)
"""


class InventoryStore:
    """1接続を所有する在庫操作窓口。各書き込みは単一トランザクション。"""

    def __init__(self, db_path: str | Path):
        # 既存の旧DBは読み取り専用で判定し、明示的な移行を要求する。
        self._db_path = Path(db_path).resolve()
        self._connection = schema.open_database(self._db_path)
        try:
            self._schema_version = schema._version(self._connection)
        except Exception:
            self._connection.close()
            raise

    def open_history_reader(self) -> "HistoryReader":
        """履歴画面専用の、書込み機能を持たない別接続を作成する。"""
        return HistoryReader(self._db_path)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        self._connection.close()

    @property
    def sales_enabled(self):
        return self._schema_version in (schema.V3_SCHEMA_VERSION, schema.V4_SCHEMA_VERSION)

    @property
    def lifecycle_enabled(self):
        return self._schema_version == schema.V4_SCHEMA_VERSION

    def _require_lifecycle(self):
        if not self.lifecycle_enabled:
            raise ValidationError("この操作にはv4 DBが必要です。自動移行は行いません。")

    @staticmethod
    def _require_active(product):
        if not product.is_active:
            raise ValidationError("無効商品への新規入荷・出荷・在庫調整はできません。再有効化してください。")

    @contextmanager
    def _history_write(self):
        try:
            with self._connection:
                self._connection.execute("BEGIN IMMEDIATE")
                yield
        except sqlite3.Error as exc:
            error = schema._database_error(exc)
            if error is exc:
                raise
            raise error from exc

    def _record_product_revision(self, product: Product, operation: str, *,
                                 timestamps: tuple[str, str] | None = None) -> None:
        business_date, recorded_at = timestamps if timestamps is not None else schema.current_timestamps()
        columns = "product_code, operation, business_date, recorded_at, name, case_size, reorder_point"
        values = (product.code, operation, business_date, recorded_at,
                  product.name, product.case_size, product.reorder_point)
        if self.sales_enabled:
            columns += ", sale_unit_price_yen"
            values += (product.sale_unit_price_yen,)
        if self._schema_version == schema.V4_SCHEMA_VERSION:
            columns += ", is_active"
            values += (int(product.is_active),)
        cursor = self._connection.execute(
            f"INSERT INTO product_revisions ({columns}) VALUES ({','.join('?' for _ in values)})", values)
        if cursor.rowcount != 1:
            raise sqlite3.IntegrityError("商品変更履歴を保存できませんでした。")

    def _record_movement(self, product: Product, kind: str, quantity_delta: int,
                         *, cases: int | None = None,
                         bottles: int | None = None,
                         reversal_of_id: int | None = None,
                         reason: str | None = None,
                         supplier: str | None = None,
                         purchase_total_yen: int | None = None,
                          timestamps: tuple[str, str] | None = None) -> int:
        revision = self._connection.execute(
            """SELECT id FROM product_revisions WHERE product_code = ?
               ORDER BY id DESC LIMIT 1""", (product.code,),
        ).fetchone()
        if revision is None:
            raise sqlite3.IntegrityError("商品版が存在しないため在庫を記録できません。")
        business_date, recorded_at = timestamps if timestamps is not None else schema.current_timestamps()
        cursor = self._connection.execute(
            """INSERT INTO stock_movements
               (product_code, product_revision_id, kind, quantity_delta,
                business_date, recorded_at, receive_cases, receive_bottles,
                case_size_at_receipt, reversal_of_id, reason, supplier, purchase_total_yen)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (product.code, revision["id"], kind, quantity_delta,
             business_date, recorded_at, cases, bottles,
             product.case_size if kind == "receipt" else None, reversal_of_id, reason,
             supplier, purchase_total_yen),
        )
        if cursor.rowcount != 1:
            raise sqlite3.IntegrityError("在庫変動履歴を保存できませんでした。")
        return cursor.lastrowid

    @staticmethod
    def _product(row: sqlite3.Row) -> Product:
        values = {column: row[column] for column in schema.PRODUCT_COLUMNS}
        if "sale_unit_price_yen" in row.keys():
            values["sale_unit_price_yen"] = row["sale_unit_price_yen"]
        if "is_active" in row.keys():
            values["is_active"] = bool(row["is_active"])
        return Product(**values)

    def get_product(self, code: str) -> Product:
        code = _required_text(code, "商品コード")
        row = self._connection.execute(
            "SELECT * FROM products WHERE code = ?",
            (code,),
        ).fetchone()
        if row is None:
            raise ValidationError("商品が見つかりません。一覧から商品を選択してください。")
        return self._product(row)

    def list_products(self, search: str = "", *, include_inactive: bool = False) -> list[Product]:
        # instrにより % や _ もワイルドカードではなく通常の文字として検索する。
        if type(include_inactive) is not bool:
            raise ValidationError("無効商品の表示指定が正しくありません。")
        search = search.strip()
        active = "AND is_active = 1" if self.lifecycle_enabled and not include_inactive else ""
        rows = self._connection.execute(
            f"""SELECT * FROM products
               WHERE (instr(code, ?) > 0 OR instr(name, ?) > 0) {active}
               ORDER BY code COLLATE NOCASE, code""",
            (search, search),
        ).fetchall()
        return [self._product(row) for row in rows]

    def suggest_product_names(self, search: str) -> list[Product]:
        """商品名だけを部分一致で検索し、無効商品も含む全候補を安定順で返す。"""
        search = search.strip()
        if not search:
            return []
        # instrの引数に渡し、%・_・引用符も通常の文字として読み取る。
        rows = self._connection.execute(
            """SELECT * FROM products WHERE instr(name, ?) > 0
               ORDER BY code COLLATE NOCASE, code""", (search,),
        ).fetchall()
        return [self._product(row) for row in rows]

    def _set_product_active(self, code, is_active, *, expected_product=None):
        self._require_lifecycle()
        code = _required_text(code, "商品コード")
        with self._history_write():
            product = self.get_product(code)
            if expected_product is not None and product != expected_product:
                raise ConflictError("商品情報が変更されています。最新の状態を確認してください。")
            if product.is_active != is_active:
                # v4の状態トリガーだけが商品版を追記する。
                self._connection.execute("UPDATE products SET is_active=? WHERE code=?", (int(is_active), code))
            updated = self.get_product(code)
        return updated

    def deactivate_product(self, code, *, expected_product=None):
        return self._set_product_active(code, False, expected_product=expected_product)

    def reactivate_product(self, code, *, expected_product=None):
        return self._set_product_active(code, True, expected_product=expected_product)

    def check_deletion(self, code):
        self._require_lifecycle()
        product = self.get_product(code)
        if product.stock != 0:
            return DeletionCheck(False, "在庫が残っています。在庫を0個にしてから完全削除してください。")
        pending = self._connection.execute("""
            SELECT 1 FROM stock_movements m WHERE m.product_code=? AND m.kind!='reversal'
            AND NOT EXISTS(SELECT 1 FROM stock_movements r WHERE r.reversal_of_id=m.id) LIMIT 1
        """, (product.code,)).fetchone()
        if pending is not None:
            return DeletionCheck(False, "未取消の在庫変更履歴があります。初期在庫を含め、すべて正式に取り消してください。")
        return DeletionCheck(True)

    def delete_product(self, code, *, expected_product=None, expected_revision_id=None):
        self._require_lifecycle()
        code = _required_text(code, "商品コード")
        with self._history_write():
            product = self.get_product(code)
            if expected_product is not None and product != expected_product:
                raise ConflictError("商品情報が変更されています。最新の状態を確認してください。")
            revision = self._connection.execute(
                "SELECT COALESCE(MAX(id),0) FROM product_revisions WHERE product_code=?", (code,)).fetchone()[0]
            if expected_revision_id is not None and revision != expected_revision_id:
                raise ConflictError("商品履歴が変更されています。最新の状態を確認してください。")
            check = self.check_deletion(code)
            if not check.can_delete:
                raise ValidationError(check.reason)
            # 関連履歴は条件付きDELETEトリガーが同一文内で削除する。
            self._connection.execute("DELETE FROM products WHERE code=?", (code,))

    @staticmethod
    def _product_history(row: sqlite3.Row) -> ProductHistory:
        before = None if row["before_name"] is None else ProductSnapshot(
            row["before_name"], row["before_case_size"], row["before_reorder_point"],
            row["before_sale_unit_price_yen"] if "before_sale_unit_price_yen" in row.keys() else None,
            is_active=bool(row["before_is_active"]) if "before_is_active" in row.keys() else None)
        return ProductHistory(
            row["id"], row["product_code"], row["operation"], row["business_date"],
            row["recorded_at"], before,
            ProductSnapshot(row["name"], row["case_size"], row["reorder_point"],
                            row["sale_unit_price_yen"] if "sale_unit_price_yen" in row.keys() else None,
                            is_active=bool(row["is_active"]) if "is_active" in row.keys() else None),
        )

    @staticmethod
    def _stock_history(row: sqlite3.Row) -> StockMovement:
        values = {name: row[name] for name in StockMovement.__dataclass_fields__
                  if name in row.keys() and name != "sale_unit_price_yen"}
        # The reserved movement column is not a sales source, including in old DBs.
        values["sale_unit_price_yen"] = row["shipment_price"] if "shipment_price" in row.keys() else None
        return StockMovement(**values)

    def _history_query(self, source):
        query = _PRODUCT_HISTORY_SQL if source == "product" else _STOCK_HISTORY_SQL
        if self.sales_enabled:
            if source == "product":
                query = query.replace("p.reorder_point AS before_reorder_point",
                                      "p.reorder_point AS before_reorder_point, "
                                      "p.sale_unit_price_yen AS before_sale_unit_price_yen")
            else:
                query = query.replace("SELECT m.*,", "SELECT m.*, s.shipment_kind, s.other_reason, "
                                      "s.revision_no AS shipment_revision_no, s.sale_unit_price_yen AS shipment_price,")
                query += _SHIPMENT_JOIN
        if source == "product" and self._schema_version == schema.V4_SCHEMA_VERSION:
            query = query.replace("p.reorder_point AS before_reorder_point",
                                  "p.is_active AS before_is_active, p.reorder_point AS before_reorder_point")
        return query

    def _history_page(self, filters: HistoryCursor, limit: int) -> HistoryPage:
        alias = "r" if filters.source == "product" else "m"
        conditions, parameters = [], []
        for column, operator, value in (
            ("product_code", "=", filters.product_code),
            ("kind", "=", filters.kind),
            ("business_date", ">=", filters.date_start),
            ("business_date", "<=", filters.date_end),
            ("id", "<", filters.before_id),
        ):
            if value is not None:
                conditions.append(f"{alias}.{column} {operator} ?")
                parameters.append(value)
        query = self._history_query(filters.source)
        if filters.kind == "shipment" and filters.shipment_kind is not None:
            if not self.sales_enabled:
                # v1/v2の出荷はすべて付帯情報がなく、出荷区分テーブルを参照しない。
                if filters.shipment_kind != "UNKNOWN":
                    conditions.append("0")
            elif filters.shipment_kind == "UNKNOWN":
                conditions.append("s.shipment_kind IS NULL")
            else:
                conditions.append("s.shipment_kind = ?")
                parameters.append(filters.shipment_kind)
        if filters.pending_sales_only:
            if not self.sales_enabled:
                conditions.append("0")
            else:
                conditions.extend(("m.kind = 'shipment'", "s.shipment_kind = 'SALE'", "s.sale_unit_price_yen IS NULL",
                                   "NOT EXISTS(SELECT 1 FROM stock_movements WHERE reversal_of_id = m.id)"))
        if filters.source == "stock" and filters.exclude_reversals:
            # Filter only list targets; cancellation links still see the complete ledger.
            conditions.append("m.kind != 'reversal'")
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        # One extra row establishes whether a next page exists; no balances here.
        rows = self._connection.execute(
            query + f" ORDER BY {alias}.id DESC LIMIT ?", (*parameters, limit + 1),
        ).fetchall()
        mapper = self._product_history if filters.source == "product" else self._stock_history
        items = tuple(mapper(row) for row in rows[:limit])
        next_cursor = None
        if len(rows) > limit:
            next_cursor = HistoryCursor(
                filters.source, items[-1].id, filters.product_code, filters.kind,
                filters.date_start, filters.date_end,
                exclude_reversals=filters.exclude_reversals, pending_sales_only=filters.pending_sales_only,
                shipment_kind=filters.shipment_kind)
        return HistoryPage(items, next_cursor)

    @_database_errors
    def list_product_history(self, product_code: str | None = None, *, limit: int = 50,
                             cursor: HistoryCursor | None = None) -> HistoryPage:
        """商品版をID降順で取得。次ページは返却カーソルだけで条件を継承する。"""
        filters = _history_filter("product", product_code, None, None, None, limit, cursor)
        return self._history_page(filters, limit)

    @_database_errors
    def get_product_history(self, history_id: str | int) -> ProductHistory:
        history_id = _integer(history_id, "履歴ID", 1)
        row = self._connection.execute(
            self._history_query("product") + " WHERE r.id = ?", (history_id,),
        ).fetchone()
        if row is None:
            raise ValidationError("商品マスタ履歴が存在しません。")
        return self._product_history(row)

    @_database_errors
    def list_stock_history(self, *, product_code: str | None = None, kind: str | None = None,
                           date_start: str | None = None, date_end: str | None = None,
                           limit: int = 50, cursor: HistoryCursor | None = None,
                            exclude_reversals: bool | None = None,
                            pending_sales_only: bool | None = None,
                            shipment_kind: str | None = None) -> HistoryPage:
        """在庫履歴一覧。除外条件は省略時にカーソルを継承し、初回は全履歴を返す。"""
        filters = _history_filter("stock", product_code, kind, date_start, date_end, limit, cursor,
                                  exclude_reversals=exclude_reversals, pending_sales_only=pending_sales_only,
                                  shipment_kind=shipment_kind)
        return self._history_page(filters, limit)

    @_database_errors
    def get_stock_history(self, history_id: str | int) -> StockMovementDetail:
        history_id = _integer(history_id, "履歴ID", 1)
        row = self._connection.execute(
            self._history_query("stock") + " WHERE m.id = ?", (history_id,),
        ).fetchone()
        if row is None:
            raise ValidationError("在庫変動履歴が存在しません。")
        movement = self._stock_history(row)
        # Python integers avoid SQLite SUM intermediate overflow in long ledgers.
        stock_before = sum(item[0] for item in self._connection.execute(
            "SELECT quantity_delta FROM stock_movements WHERE product_code = ? AND id < ?",
            (movement.product_code, movement.id),
        ))
        return StockMovementDetail(**vars(movement), stock_before=stock_before,
                                   stock_after=stock_before + movement.quantity_delta)

    def _expected_kind(self, expected_kind: str | None) -> None:
        kinds = ("receipt", "shipment", "adjustment", "opening") if self.lifecycle_enabled else ("receipt", "shipment")
        if expected_kind is not None and expected_kind not in kinds:
            raise ValidationError("取消の期待種別は入荷または出荷を指定してください。")

    def _cancellation_target(self, history_id: int) -> sqlite3.Row | None:
        return self._connection.execute("""
            SELECT m.*, p.stock,
                   (SELECT id FROM stock_movements WHERE reversal_of_id = m.id) AS reversal_id
            FROM stock_movements m JOIN products p ON p.code = m.product_code
            WHERE m.id = ?
        """, (history_id,)).fetchone()

    def _cancellation_check(self, row: sqlite3.Row | None,
                            expected_kind: str | None) -> CancellationCheck:
        reason = None
        if row is None:
            reason = "NOT_FOUND"
        elif row["reversal_id"] is not None:
            reason = "ALREADY_CANCELLED"
        elif row["kind"] == "opening" and not self.lifecycle_enabled:
            reason = "OPENING"
        elif row["kind"] == "reversal":
            reason = "REVERSAL"
        elif row["kind"] not in (("opening", "receipt", "shipment", "adjustment") if self.lifecycle_enabled
                                 else ("receipt", "shipment")) or (
                expected_kind is not None and row["kind"] != expected_kind):
            reason = "UNSUPPORTED_KIND"
        elif row["kind"] == "opening" and self._connection.execute("""
                SELECT 1 FROM stock_movements m WHERE m.product_code=? AND m.id>? AND m.kind!='reversal'
                AND NOT EXISTS(SELECT 1 FROM stock_movements r WHERE r.reversal_of_id=m.id) LIMIT 1
                """, (row["product_code"], row["id"])).fetchone() is not None:
            reason = "PENDING_MOVEMENTS"
        elif row["stock"] - row["quantity_delta"] < 0:
            reason = "NEGATIVE_STOCK"
        elif row["stock"] - row["quantity_delta"] > MAX_INTEGER:
            reason = "INTEGER_OVERFLOW"
        return CancellationCheck(reason is None, reason, CANCELLATION_REASONS.get(reason))

    @_database_errors
    def check_cancellation(self, history_id: str | int,
                           expected_kind: str | None = None) -> CancellationCheck:
        """読み取り専用の事前判定。実取消は書込ロック取得後に再判定する。"""
        history_id = _integer(history_id, "履歴ID", 1)
        self._expected_kind(expected_kind)
        return self._cancellation_check(self._cancellation_target(history_id), expected_kind)

    def _cancel(self, history_id: str | int, expected_kind: str) -> Product:
        history_id = _integer(history_id, "履歴ID", 1)
        with self._history_write():
            target = self._cancellation_target(history_id)
            check = self._cancellation_check(target, expected_kind)
            if not check.can_cancel:
                raise CancellationError(check.reason_code)
            # Derive both product and quantity exclusively from the original row.
            product = self.get_product(target["product_code"])
            delta = -target["quantity_delta"]
            if self._schema_version != schema.V4_SCHEMA_VERSION:
                self._connection.execute(
                    "UPDATE products SET stock = ? WHERE code = ?",
                    (product.stock + delta, product.code),
                )
            updated = self.get_product(product.code)
            self._record_movement(updated, "reversal", delta, reversal_of_id=target["id"])
            if self._schema_version == schema.V4_SCHEMA_VERSION:
                updated = self.get_product(product.code)
        return updated

    def cancel_receipt(self, history_id: str | int) -> Product:
        """入荷を全量取消。元履歴は変更しない。"""
        return self._cancel(history_id, "receipt")

    def cancel_shipment(self, history_id: str | int) -> Product:
        """販売出荷を全量取消し、取消元IDを記録する。"""
        return self._cancel(history_id, "shipment")

    def cancel_adjustment(self, history_id: str | int) -> Product:
        self._require_lifecycle()
        return self._cancel(history_id, "adjustment")

    def cancel_opening(self, history_id: str | int) -> Product:
        self._require_lifecycle()
        return self._cancel(history_id, "opening")

    def adjust_stock(self, code: str, quantity_delta: str | int, reason_code: str, *,
                     expected_stock: int | None = None, reason_text: str | None = None) -> Product:
        code = _required_text(code, "商品コード")
        if expected_stock is not None and (
                type(expected_stock) is not int or not 0 <= expected_stock <= MAX_INTEGER):
            raise ValidationError("確認時の在庫は0以上の整数の範囲で指定してください。")
        reason = adjustment_reason(reason_code, reason_text)
        if isinstance(quantity_delta, str):
            text = quantity_delta.strip()
            if re.fullmatch(r"[+-]?[0-9]+", text) is None:
                raise ValidationError("増減数量は符号付きの半角整数で入力してください。")
            magnitude = _integer(text.lstrip("+-"), "増減数量")
            delta = -magnitude if text.startswith("-") else magnitude
        elif type(quantity_delta) is int and -MAX_INTEGER <= quantity_delta <= MAX_INTEGER:
            delta = quantity_delta
        else:
            raise ValidationError("増減数量は整数の範囲で入力してください。")
        if delta == 0:
            raise ValidationError("増減数量は0以外にしてください。")
        with self._history_write():
            product = self.get_product(code)
            self._require_active(product)
            if expected_stock is not None and product.stock != expected_stock:
                raise ConflictError("在庫が変更されました。最新の在庫を確認してください")
            stock = product.stock + delta
            if stock < 0:
                raise ValidationError("調整すると負在庫になります。")
            if stock > MAX_INTEGER:
                raise ValidationError("調整すると在庫の整数上限を超えます。")
            if self._schema_version != schema.V4_SCHEMA_VERSION:
                self._connection.execute(
                    "UPDATE products SET stock = ? WHERE code = ?", (stock, code),
                )
            updated = self.get_product(code)
            self._record_movement(updated, "adjustment", delta, reason=reason)
            if self._schema_version == schema.V4_SCHEMA_VERSION:
                updated = self.get_product(code)
        return updated

    def add_product(self, code: str, name: str, case_size: str | int,
                    reorder_point: str | int, *, sale_unit_price_yen=None) -> Product:
        code = validate_new_product_code(code)
        name = _required_text(name, "商品名")
        case_size = _integer(case_size, "ケース入数", 1)
        reorder_point = _integer(reorder_point, "発注点")
        price = sale_price(sale_unit_price_yen)
        if price is not None and not self.sales_enabled:
            raise ValidationError("販売単価の登録にはv3 DBが必要です。")
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if self._connection.execute(
                "SELECT 1 FROM products WHERE code = ?", (code,),
            ).fetchone() is not None:
                raise ValidationError("商品コードが重複しています。別のコードを入力してください。")
            product = self._insert_product(code, name, case_size, reorder_point, sale_unit_price_yen=price)
        return product

    def _insert_product(self, code, name, case_size, reorder_point, stock=0, *, timestamps=None,
                        sale_unit_price_yen=None):
        """Guard new codes here too; caller owns other checks and the transaction."""
        code = validate_new_product_code(code)
        initial_stock = 0 if self._schema_version == schema.V4_SCHEMA_VERSION else stock
        self._connection.execute(
            "INSERT INTO products (code, name, case_size, reorder_point, stock) VALUES (?, ?, ?, ?, ?)",
            (code, name, case_size, reorder_point, initial_stock),
        )
        if self.sales_enabled:
            self._connection.execute("UPDATE products SET sale_unit_price_yen = ? WHERE code = ?",
                                     (sale_unit_price_yen, code))
        product = self.get_product(code)
        self._record_product_revision(product, "create", timestamps=timestamps)
        return product

    def _check_import_duplicates(self, rows):
        for row in rows:
            if self._connection.execute("SELECT 1 FROM products WHERE code = ?", (row.code,)).fetchone():
                raise CsvImportError(row.line_number, "商品コード", "既存の商品コードと重複しています。")

    @_database_errors
    def prepare_product_import(self, rows) -> tuple[InitialProduct, ...]:
        """Read-only preview; the writer must repeat checks after acquiring its lock."""
        rows = validate_initial_products(rows)
        self._check_import_prices(rows)
        self._check_import_duplicates(rows)
        return rows

    def _check_import_prices(self, rows):
        if not self.sales_enabled:
            for row in rows:
                if row.sale_unit_price_yen is not None:
                    raise CsvImportError(row.line_number, SALE_PRICE_CSV_COLUMN, "販売単価の登録にはv3/v4 DBが必要です。")

    def _import_counts(self):
        return tuple(self._connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                     for table in ("products", "product_revisions", "stock_movements"))

    def _verify_product_import(self, rows, before, timestamps):
        error = ValidationError("CSV取込の件数・在庫・履歴の整合性を確認できないため、全件を取り消しました。")
        if self._import_counts() != tuple(count + len(rows) for count in before):
            raise error
        for row in rows:
            if self.get_product(row.code) != Product(row.code, row.name, row.case_size, row.reorder_point,
                                                     row.stock, row.sale_unit_price_yen):
                raise error
            revisions = self._connection.execute(
                "SELECT * FROM product_revisions WHERE product_code = ?", (row.code,)).fetchall()
            movements = self._connection.execute(
                "SELECT * FROM stock_movements WHERE product_code = ?", (row.code,)).fetchall()
            if len(revisions) != 1 or len(movements) != 1:
                raise error
            revision, movement = dict(revisions[0]), dict(movements[0])
            revision_id = revision.pop("id")
            movement.pop("id")
            if self.sales_enabled and revision.pop("sale_unit_price_yen", _UNCHANGED) != row.sale_unit_price_yen:
                raise error
            if self._schema_version == schema.V4_SCHEMA_VERSION and revision.pop("is_active", None) != 1:
                raise error
            if revision != dict(product_code=row.code, operation="create", business_date=timestamps[0],
                                recorded_at=timestamps[1], name=row.name, case_size=row.case_size,
                                reorder_point=row.reorder_point):
                raise error
            if movement != dict(product_code=row.code, product_revision_id=revision_id, kind="opening",
                                quantity_delta=row.stock, business_date=timestamps[0], recorded_at=timestamps[1],
                                receive_cases=None, receive_bottles=None, case_size_at_receipt=None,
                                reversal_of_id=None, reason=None, supplier=None, purchase_total_yen=None,
                                sale_unit_price_yen=None):
                raise error

    def import_products(self, rows) -> ProductImportResult:
        rows = validate_initial_products(rows)
        self._check_import_prices(rows)
        with self._history_write():
            # 確認とロック取得後に、全行共通の処理日時を一度だけ取得する。
            timestamps = schema.current_timestamps()
            self._check_import_duplicates(rows)
            before = self._import_counts()
            for row in rows:
                product = self._insert_product(row.code, row.name, row.case_size, row.reorder_point,
                                               row.stock, timestamps=timestamps,
                                               sale_unit_price_yen=row.sale_unit_price_yen)
                self._record_movement(product, "opening", row.stock, timestamps=timestamps)
            self._verify_product_import(rows, before, timestamps)
        return ProductImportResult(len(rows), sum(row.stock for row in rows))

    def _require_price_updates(self):
        if not self.sales_enabled:
            raise ValidationError("販売単価の一括更新にはv3/v4 DBが必要です。自動移行は行いません。")

    def _latest_product_revision_id(self, code):
        return self._connection.execute(
            "SELECT COALESCE(MAX(id),0) FROM product_revisions WHERE product_code=?", (code,)).fetchone()[0]

    @_database_errors
    def prepare_sale_price_update(self, rows) -> tuple[SalePriceUpdatePreview, ...]:
        """短い読取トランザクションで、確認画面へ渡す不変の更新予定を作る。"""
        self._require_price_updates()
        rows = validate_sale_price_updates(rows)
        planned = []
        with self._connection:
            self._connection.execute("BEGIN")
            for row in rows:
                try:
                    product = self.get_product(row.code)
                except ValidationError as exc:
                    raise CsvImportError(row.line_number, "商品コード", "未登録の商品コードです。") from exc
                revision = self._latest_product_revision_id(row.code)
                if revision == 0:
                    raise ValidationError("商品変更履歴を確認できないため、一括更新できません。")
                planned.append(SalePriceUpdatePreview(row, product, revision))
        return tuple(planned)

    def _verify_sale_price_update(self, plan, products, before, timestamps):
        error = ValidationError("単価更新の件数・商品・変更履歴の整合性を確認できないため、全件を取り消しました。")
        changed = sum(item.changed for item in plan)
        if self._import_counts() != (before[0], before[1] + changed, before[2]):
            raise error
        for item, product in zip(plan, products):
            if self.get_product(product.code) != replace(product, sale_unit_price_yen=item.after_price):
                raise error
            revisions = self._connection.execute(
                "SELECT * FROM product_revisions WHERE product_code=? AND id>? ORDER BY id",
                (product.code, item.revision_id)).fetchall()
            if len(revisions) != int(item.changed):
                raise error
            if item.changed:
                actual = dict(revisions[0])
                actual.pop("id")
                expected = dict(product_code=product.code, operation="update", business_date=timestamps[0],
                                recorded_at=timestamps[1], name=product.name, case_size=product.case_size,
                                reorder_point=product.reorder_point, sale_unit_price_yen=item.after_price)
                if self.lifecycle_enabled:
                    expected["is_active"] = int(product.is_active)
                if actual != expected:
                    raise error

    def update_sale_prices(self, plan) -> SalePriceUpdateResult:
        """単価だけを一括更新し、版照合・履歴・保存後検証を一度の確定で行う。"""
        self._require_price_updates()
        plan = tuple(plan)
        if not plan or any(not isinstance(item, SalePriceUpdatePreview) for item in plan):
            raise ValidationError("確認済みの単価更新予定を指定してください。")
        rows = validate_sale_price_updates(item.row for item in plan)
        plan = tuple(replace(item, row=row) for item, row in zip(plan, rows))
        if any(type(item.revision_id) is not int or item.revision_id <= 0
               or not isinstance(item.product, Product) or item.product.code != item.row.code for item in plan):
            raise ValidationError("単価更新予定の商品・版が正しくありません。")
        with self._history_write():
            products = []
            for item in plan:
                try:
                    current = self.get_product(item.row.code)
                except ValidationError as exc:
                    raise ConflictError(f"{item.row.code}の商品が削除されています。CSVを再確認してください。") from exc
                # 在庫だけの変動は許可し、マスタの往復変更とコード再利用は版IDで拒否する。
                if (self._latest_product_revision_id(current.code) != item.revision_id
                        or current != replace(item.product, stock=current.stock)):
                    raise ConflictError(f"{current.code}の商品情報が変更されています。更新予定を読み込み直してください。")
                products.append(current)
            before = self._import_counts()
            timestamps = schema.current_timestamps()
            for item, product in zip(plan, products):
                if not item.changed:
                    continue
                cursor = self._connection.execute(
                    "UPDATE products SET sale_unit_price_yen=? WHERE code=? AND sale_unit_price_yen IS ?",
                    (item.after_price, product.code, product.sale_unit_price_yen))
                if cursor.rowcount != 1:
                    raise sqlite3.IntegrityError("販売単価を保存できませんでした。")
                self._record_product_revision(self.get_product(product.code), "update", timestamps=timestamps)
            self._verify_sale_price_update(plan, products, before, timestamps)
        changed = sum(item.changed for item in plan)
        return SalePriceUpdateResult(changed, sum(item.changed and item.after_price is None for item in plan),
                                     len(plan) - changed)

    def update_product(self, code: str, name: str, case_size: str | int,
                       reorder_point: str | int, *,
                       expected_product: Product | None = None,
                       sale_unit_price_yen=_UNCHANGED) -> Product:
        code = _required_text(code, "商品コード")
        name = _required_text(name, "商品名")
        case_size = _integer(case_size, "ケース入数", 1)
        reorder_point = _integer(reorder_point, "発注点")
        price = _UNCHANGED if sale_unit_price_yen is _UNCHANGED else sale_price(sale_unit_price_yen)
        sales_enabled = self.sales_enabled
        if not sales_enabled and price is not _UNCHANGED and price is not None:
            raise ValidationError("販売単価の変更にはv3 DBが必要です。")
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if expected_product is None:
                expected_product = self.get_product(code)
            if expected_product.code != code:
                raise ConflictError("他の画面で更新されています。最新の情報を読み込み直してください")
            # 読込値の比較と更新を一つのSQLにし、確認後の上書き競合を防ぐ。
            assignments = "name = ?, case_size = ?, reorder_point = ?"
            values = (name, case_size, reorder_point)
            condition = "code = ? AND name = ? AND case_size = ? AND reorder_point = ? AND stock = ?"
            previous = (code, expected_product.name, expected_product.case_size,
                        expected_product.reorder_point, expected_product.stock)
            if sales_enabled:
                assignments += ", sale_unit_price_yen = ?"
                values += (expected_product.sale_unit_price_yen if price is _UNCHANGED else price,)
                condition += " AND sale_unit_price_yen IS ?"
                previous += (expected_product.sale_unit_price_yen,)
            if self.lifecycle_enabled:
                condition += " AND is_active = ?"
                previous += (int(expected_product.is_active),)
            cursor = self._connection.execute(f"UPDATE products SET {assignments} WHERE {condition}", values + previous)
            if cursor.rowcount != 1:
                raise ConflictError("他の画面で更新されています。最新の情報を読み込み直してください")
            product = self.get_product(code)
            if (product.name, product.case_size, product.reorder_point, product.sale_unit_price_yen) != (
                expected_product.name, expected_product.case_size,
                expected_product.reorder_point,
                expected_product.sale_unit_price_yen,
            ):
                self._record_product_revision(product, "update")
        return product

    # 公開済みのキーワード引数と v4 の列名を維持し、すべて単品の数量として扱う。
    def receive(self, code: str, cases: str | int = "", bottles: str | int = "", *,
                expected_case_size: int | None = None) -> Product:
        return self._receive(code, cases, bottles, expected_case_size=expected_case_size)

    def _receive(self, code: str, cases: str | int, bottles: str | int, *,
                 expected_case_size: int | None = None,
                 supplier_id: int | None = None,
                 purchase_total_yen: int | None = None) -> Product:
        code = _required_text(code, "商品コード")
        cases = _integer(cases, "入荷ケース数", blank_zero=True)
        loose_units = _integer(bottles, "入荷数量", blank_zero=True)
        with self._connection:
            # ケース入数の読み取りから更新までをロックし、入数編集との競合も防ぐ。
            self._connection.execute("BEGIN IMMEDIATE")
            product = self.get_product(code)
            self._require_active(product)
            if expected_case_size is not None and product.case_size != expected_case_size:
                raise ConflictError("商品情報が更新されています。最新のケース入数を確認してください")
            amount = cases * product.case_size + loose_units
            if amount < 1:
                raise ValidationError("入荷数の合計は1個以上にしてください。")
            if product.stock + amount > MAX_INTEGER:
                raise ValidationError("数量が大きすぎます")
            supplier = None
            if supplier_id is not None:
                row = self._connection.execute(
                    "SELECT name FROM suppliers WHERE id = ? AND is_active = 1", (supplier_id,),
                ).fetchone()
                if row is None:
                    raise ValidationError("有効な仕入先が見つかりません。")
                supplier = row["name"]
            if getattr(self, "_schema_version", None) != schema.V4_SCHEMA_VERSION:
                self._connection.execute(
                    "UPDATE products SET stock = stock + ? WHERE code = ?", (amount, code)
                )
            updated = self.get_product(code)
            self._record_movement(updated, "receipt", amount, cases=cases, bottles=loose_units,
                                  supplier=supplier, purchase_total_yen=purchase_total_yen)
            if getattr(self, "_schema_version", None) == schema.V4_SCHEMA_VERSION:
                updated = self.get_product(code)
        return updated

    def ship(self, code: str, bottles: str | int, *, shipment_kind=None,
             sale_unit_price_yen=None, other_reason=None) -> Product:
        code = _required_text(code, "商品コード")
        quantity = _integer(bottles, "出荷数量", 1)
        sales_enabled = self.sales_enabled
        price = sale_price(sale_unit_price_yen)
        if sales_enabled:
            if not isinstance(shipment_kind, str) or shipment_kind not in SHIPMENT_KINDS:
                raise ValidationError("出荷区分を販売・補充用出荷（非販売）・その他から選択してください。")
            if shipment_kind != "SALE" and price is not None:
                raise ValidationError("販売以外の出荷には販売単価を指定できません。")
            if other_reason is not None:
                if shipment_kind != "OTHER":
                    raise ValidationError("出荷理由は「その他」の出荷だけに指定できます。")
                if not isinstance(other_reason, str) or any(
                        unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp") for char in other_reason):
                    raise ValidationError("その他の出荷理由は改行・制御文字を含まない1行で入力してください。")
                other_reason = other_reason.strip() or None
                if other_reason is not None and len(other_reason) > 200:
                    raise ValidationError("その他の出荷理由は200文字以内で入力してください。")
        elif shipment_kind is not None or price is not None or other_reason is not None:
            raise ValidationError("出荷区分・販売単価の保存にはv3 DBが必要です。")
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if self.lifecycle_enabled:
                self._require_active(self.get_product(code))
            # 条件判定と減算を同じSQLにし、複数接続からの出荷でも負在庫を防ぐ。
            if self._schema_version == schema.V4_SCHEMA_VERSION:
                cursor = None
            else:
                cursor = self._connection.execute(
                    "UPDATE products SET stock = stock - ? WHERE code = ? AND stock >= ?",
                    (quantity, code, quantity),
                )
            product = self.get_product(code)
            if (cursor is None and product.stock < quantity) or (cursor is not None and cursor.rowcount != 1):
                raise ValidationError(f"出荷数が在庫（{product.stock}個）を超えています。")
            timestamps = schema.current_timestamps()
            movement_id = self._record_movement(product, "shipment", -quantity, timestamps=timestamps)
            if sales_enabled:
                attachment = self._connection.execute("""
                    INSERT INTO shipment_revisions
                        (shipment_movement_id, revision_no, shipment_kind, sale_unit_price_yen, other_reason, recorded_at)
                    VALUES (?, 0, ?, ?, ?, ?)
                """, (movement_id, shipment_kind, price, other_reason, timestamps[1]))
                if attachment.rowcount != 1:
                    raise sqlite3.IntegrityError("出荷付帯情報を保存できませんでした。")
            if self._schema_version == schema.V4_SCHEMA_VERSION:
                product = self.get_product(code)
        return product

    @_database_errors
    def confirm_sale_price(self, shipment_id, *, expected_revision_no, sale_unit_price_yen):
        """販売単価を確定・変更する。同額は履歴を増やさず、期待版は常に照合する。"""
        if not self.sales_enabled:
            raise ValidationError("販売単価の確定にはv3 DBが必要です。")
        shipment_id = _integer(shipment_id, "出荷ID", 1)
        expected_revision_no = _integer(expected_revision_no, "確認時の版番号")
        price = sale_price(sale_unit_price_yen)
        if price is None:
            raise ValidationError("販売単価を入力してください。")
        with self._history_write():
            target = self.get_stock_history(shipment_id)
            if target.kind != "shipment" or target.shipment_kind != "SALE":
                raise ValidationError("販売の出荷履歴を選択してください。")
            if target.is_cancelled:
                raise ValidationError("取消済みの販売は確定できません。")
            if target.shipment_revision_no != expected_revision_no:
                raise ConflictError("販売情報が更新されています。最新の履歴を再取得してください。")
            if target.sale_unit_price_yen == price:
                return target
            confirmation = self._connection.execute("""
                INSERT INTO shipment_revisions
                    (shipment_movement_id, revision_no, shipment_kind, sale_unit_price_yen, other_reason, recorded_at)
                VALUES (?, ?, 'SALE', ?, NULL, ?)
            """, (shipment_id, expected_revision_no + 1, price, schema.current_timestamps()[1]))
            if confirmation.rowcount != 1:
                raise sqlite3.IntegrityError("販売単価の確定情報を保存できませんでした。")
            updated = self.get_stock_history(shipment_id)
        return updated

    @_database_errors
    def sales_summary(self, month=None):
        if not self.sales_enabled:
            raise ValidationError("売上集計にはv3 DBが必要です。")
        month = schema.current_timestamps()[0][:7] if month is None else month
        if not isinstance(month, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}", month) is None:
            raise ValidationError("集計月はYYYY-MM形式で指定してください。")
        _business_date(month + "-01")
        rows = self._connection.execute("""
            SELECT -m.quantity_delta, s.sale_unit_price_yen FROM stock_movements m
        """ + _SHIPMENT_JOIN + """
            WHERE m.kind = 'shipment' AND s.shipment_kind = 'SALE' AND substr(m.business_date, 1, 7) = ?
            AND NOT EXISTS(SELECT 1 FROM stock_movements WHERE reversal_of_id = m.id)
        """, (month,))
        total = pending_count = pending_quantity = 0
        for quantity, price in rows:
            if price is None:
                pending_count += 1
                pending_quantity += quantity
            else:
                total += quantity * price
        return {"month": month, "total_yen": total, "pending_count": pending_count,
                "pending_quantity": pending_quantity}


class HistoryReader:
    """検証済みの既存DBだけをmode=roで開く、履歴参照専用の窓口。

    InventoryStoreの既存参照処理を共有し、登録・在庫操作は公開しない。
    スキーマ判定に失敗しても書込み接続で再試行せず、初期化・移行もしない。
    """

    @_database_errors
    def __init__(self, db_path: str | Path):
        connection = schema._connect(Path(db_path), "ro")
        try:
            state = schema._classify(connection)
            if state == "legacy":
                raise MigrationRequiredError("DBの移行が必要です。専用の移行処理を実行してください。")
            if state != "current":
                raise schema.SchemaError("履歴の参照には初期化済みのDBが必要です。")
            self._schema_version = schema._version(connection)
        except Exception:
            connection.close()
            raise
        self._connection = connection

    def close(self) -> None:
        self._connection.close()

    _product_history = staticmethod(InventoryStore._product_history)
    _stock_history = staticmethod(InventoryStore._stock_history)
    _history_page = InventoryStore._history_page
    _history_query = InventoryStore._history_query
    sales_enabled = InventoryStore.sales_enabled
    lifecycle_enabled = InventoryStore.lifecycle_enabled
    sales_summary = InventoryStore.sales_summary
    list_product_history = InventoryStore.list_product_history
    get_product_history = InventoryStore.get_product_history
    list_stock_history = InventoryStore.list_stock_history
    get_stock_history = InventoryStore.get_stock_history
