"""Create a new, isolated database for manual history GUI checks.

The destination must be supplied explicitly and must not exist. No migration,
backup, or source database is used. All records go through existing store
operations; the internal recorder is used only for a valid zero opening balance.
"""

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch

from inventory import InventoryStore
import schema


class _SampleClock:
    """Give immutable sample records repeatable dates, including JST midnight."""

    def __init__(self):
        self.instant = datetime(2026, 10, 1, 15, 30, tzinfo=timezone.utc)

    def __call__(self):
        instant = self.instant
        self.instant += timedelta(minutes=45)
        return (instant.astimezone(schema.JST).date().isoformat(),
                instant.isoformat(timespec="seconds").replace("+00:00", "Z"))


def generate_sample_db(db_path: str | Path) -> Path:
    """Exclusively create a new sample DB at an explicitly absolute path.

    On failure the newly created file is retained for inspection. An existing
    destination is rejected before any SQLite connection is attempted.
    """
    destination = Path(db_path)
    if not destination.is_absolute():
        raise ValueError("生成先DBは絶対パスで指定してください。")
    with destination.open("xb"):
        pass
    destination = destination.resolve()
    store = InventoryStore(destination)
    try:
        with patch("schema.current_timestamps", side_effect=_SampleClock()):
            for code, name, case_size in (
                ("SCLIP", "旧名テープ", 6),
                ("SNOTE", "確認用手帳小", 12),
                ("STAPE", "確認用赤ペン細", 6),
                ("SEMPTY", "在庫履歴なしの商品", 1),
            ):
                product = store.add_product(code, name, case_size, 5)
                if code != "SEMPTY":
                    # New products start at zero. Record that same opening
                    # without changing stock or manufacturing a nonzero balance.
                    with store._history_write():
                        store._record_movement(product, "opening", 0)

            # These movements retain the old product name and case size.
            store.receive("SCLIP", 1, 2)
            store.ship("SCLIP", 3)

            # Actual metadata edits also allow manual master-history paging.
            for reorder_point in range(10, 115):
                store.update_product("SCLIP", "旧名テープ", 6, reorder_point)
            store.update_product("SCLIP", "定番テープ（現行名）", 12, 5)

            # 126 ordinary movements spread across three products and dates.
            for _ in range(21):
                for code in ("SCLIP", "SNOTE", "STAPE"):
                    store.receive(code, 1, 2)
                    store.ship(code, 3)

            for delta, reason in (
                (5, "INVENTORY_COUNT"),
                (-1, "DAMAGE"),
                (-1, "DISPOSAL"),
                (2, "OTHER"),
            ):
                store.adjust_stock("SCLIP", delta, reason)

            store.receive("SNOTE", 1, 1)
            receipt_id = store.list_stock_history(product_code="SNOTE").items[0].id
            store.cancel_receipt(receipt_id)
            store.ship("STAPE", 2)
            shipment_id = store.list_stock_history(product_code="STAPE").items[0].id
            store.cancel_shipment(shipment_id)
    finally:
        store.close()
    return destination


def main(argv=None):
    parser = argparse.ArgumentParser(description="履歴GUI確認専用の新規サンプルDBを生成")
    parser.add_argument("db_path", type=Path, help="未使用の生成先DBの絶対パス（必須）")
    arguments = parser.parse_args(argv)
    try:
        destination = generate_sample_db(arguments.db_path)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"サンプルDBを生成できませんでした: {schema.database_error_message(exc)}",
              file=sys.stderr)
        return 1
    print(f"サンプルDBを生成しました: {destination}")
    print("商品4件、商品マスタ履歴110件、在庫変動履歴139件（user_version=1）")
    return 0
