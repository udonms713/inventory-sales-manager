"""履歴の表示整形とカーソルページ管理。TkinterやSQLには依存しない。"""

from datetime import datetime, timedelta, timezone

from inventory import ADJUSTMENT_REASONS, SHIPMENT_KINDS


NONE_TEXT = "なし"
JST = timezone(timedelta(hours=9))
PRODUCT_OPERATIONS = {"migration": "移行", "create": "登録", "update": "更新"}
MOVEMENT_LABELS = {
    "opening": "初期在庫", "receipt": "入荷", "shipment": "出荷",
    "adjustment": "在庫調整",
}


def value_text(value):
    """未記録と、記録済みの0や空文字を区別する。"""
    return NONE_TEXT if value is None else str(value)


def format_jst(recorded_at):
    """UTCのISO日時をJSTの分単位表示にする。不正な値は推測しない。"""
    if recorded_at is None:
        return NONE_TEXT
    try:
        instant = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return str(recorded_at)
    if instant.tzinfo is None:
        return str(recorded_at)
    return instant.astimezone(JST).strftime("%Y-%m-%d %H:%M")


def signed_quantity(quantity):
    if quantity is None:
        return NONE_TEXT
    return f"{quantity:+d}" if quantity else "0"


def movement_label(movement):
    if movement.kind == "reversal":
        original_kind = getattr(movement, "reversal_of_kind", None)
        if original_kind == "receipt":
            return "入荷取消"
        if original_kind == "shipment":
            return "出荷取消"
        if original_kind == "adjustment":
            return "在庫調整取消"
        if original_kind == "opening":
            return "初期在庫取消"
        return f"取消（元履歴種別：{value_text(original_kind)}）"
    return MOVEMENT_LABELS.get(movement.kind, value_text(movement.kind))


def reason_label(reason):
    if isinstance(reason, str) and reason.startswith("OTHER:"):
        return "その他：" + reason[len("OTHER:"):]
    if reason == "履歴導入時の期首在庫":
        # 旧移行履歴の保存値には触れず、既知の説明文だけを表示変換する。
        return "履歴導入時の初期在庫"
    return ADJUSTMENT_REASONS.get(reason, value_text(reason))


def product_row(history):
    operation = PRODUCT_OPERATIONS.get(history.operation, value_text(history.operation))
    if (history.before is not None and history.after.is_active is not None
            and history.before.is_active != history.after.is_active):
        operation = "再有効化" if history.after.is_active else "無効化"
    return (
        value_text(history.business_date), format_jst(history.recorded_at),
        value_text(history.product_code), value_text(history.after.name),
        operation,
    )


def product_details(history, *, include_sales=False):
    fields = [
        ("商品コード", value_text(history.product_code)),
        ("操作区分", PRODUCT_OPERATIONS.get(history.operation, value_text(history.operation))),
        ("業務日付", value_text(history.business_date)),
        ("記録日時（日本時間）", format_jst(history.recorded_at)),
    ]
    for prefix, snapshot in (("変更前", history.before), ("変更後", history.after)):
        attributes = (("商品名", "name"), ("ケース入数", "case_size"), ("発注点", "reorder_point"))
        if include_sales:
            attributes += (("販売単価（税込円/個）", "sale_unit_price_yen"),)
        for label, attribute in attributes:
            fields.append((f"{prefix}の{label}",
                           value_text(getattr(snapshot, attribute) if snapshot else None)))
        if history.after.is_active is not None:
            fields.append((f"{prefix}の有効状態", "なし" if snapshot is None else
                           "有効" if snapshot.is_active else "無効"))
    return tuple(fields)


def stock_row(movement, *, include_sales=False, include_lifecycle=False):
    cancellable = ("opening", "receipt", "shipment", "adjustment") if include_lifecycle else ("receipt", "shipment")
    state = "取消済み" if movement.is_cancelled else (
        "対象外" if movement.kind not in cancellable else "未取消")
    values = (
        value_text(movement.business_date), format_jst(movement.recorded_at),
        value_text(movement.product_code), value_text(movement.name),
        movement_label(movement), signed_quantity(movement.quantity_delta), state,
    )
    return values + shipment_values(movement) if include_sales else values


def shipment_values(movement):
    if movement.kind != "shipment":
        return ("対象外", "対象外", "対象外")
    kind = SHIPMENT_KINDS.get(movement.shipment_kind, "区分不明")
    if movement.shipment_kind != "SALE":
        return (kind, "対象外", "対象外")
    price = movement.sale_unit_price_yen
    return (kind, "未確定" if price is None else f"{price:,}円",
            "未確定" if price is None else f"{-movement.quantity_delta * price:,}円")


def stock_details(movement, *, include_sales=False):
    fields = (
        ("商品コード", value_text(movement.product_code)),
        ("履歴時点の商品名", value_text(movement.name)),
        ("履歴ID", value_text(movement.id)),
        ("履歴種別", movement_label(movement)),
        ("業務日付", value_text(movement.business_date)),
        ("記録日時（日本時間）", format_jst(movement.recorded_at)),
        ("増減数量", signed_quantity(movement.quantity_delta)),
        ("操作前の在庫数", value_text(movement.stock_before)),
        ("操作後の在庫数", value_text(movement.stock_after)),
        ("入荷時のケース数", value_text(movement.receive_cases)),
        ("入荷時のバラ数量", value_text(movement.receive_bottles)),
        ("当時のケース入数", value_text(movement.case_size_at_receipt)),
        ("在庫調整理由", reason_label(movement.reason)),
        ("元履歴ID", value_text(movement.reversal_of_id)),
        ("取消履歴ID", value_text(movement.reversal_id)),
        ("取消済み", "はい" if movement.is_cancelled else "いいえ"),
    )
    if include_sales:
        kind, price, total = shipment_values(movement)
        fields += (("出荷区分", kind), ("販売単価（税込円/個）", price), ("売上金額", total),
                   ("その他の出荷理由", value_text(movement.other_reason)))
    return fields


class HistoryPager:
    """既存のID降順APIを50件ずつ呼び、前ページの開始カーソルを保持する。"""

    PAGE_SIZE = 50

    def __init__(self, loader):
        self._loader = loader
        self._filters = {}
        self.invalidate()

    @property
    def filters(self):
        return dict(self._filters)

    @property
    def items(self):
        return self._items

    @property
    def page_number(self):
        return len(self._cursors)

    @property
    def has_next(self):
        return self._next_cursor is not None

    @property
    def has_previous(self):
        return len(self._cursors) > 1

    def invalidate(self):
        """検索欄の編集時に表示とカーソルを破棄する。DBにはアクセスしない。"""
        self._items = ()
        self._cursors = [None]
        self._next_cursor = None

    def search(self, **filters):
        page = self._loader(**filters, limit=self.PAGE_SIZE, cursor=None)
        self._filters = dict(filters)
        self._cursors = [None]
        self._items, self._next_cursor = page.items, page.next_cursor
        return self._items

    def refresh(self):
        return self.search(**self._filters)

    def reload_current(self):
        page = self._loader(**self._filters, limit=self.PAGE_SIZE, cursor=self._cursors[-1])
        self._items, self._next_cursor = page.items, page.next_cursor
        return self._items

    def next(self):
        if not self.has_next:
            return self._items
        cursor = self._next_cursor
        page = self._loader(**self._filters, limit=self.PAGE_SIZE, cursor=cursor)
        self._cursors.append(cursor)
        self._items, self._next_cursor = page.items, page.next_cursor
        return self._items

    def previous(self):
        if not self.has_previous:
            return self._items
        page = self._loader(**self._filters, limit=self.PAGE_SIZE,
                            cursor=self._cursors[-2])
        self._cursors.pop()
        self._items, self._next_cursor = page.items, page.next_cursor
        return self._items
