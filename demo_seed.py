"""Construct a new demo in private staging, never from a database file."""
from contextlib import closing
import os
from pathlib import Path
import tempfile

import backup
import demo_paths
from inventory import InitialProduct, InventoryStore
from receipts import ReceiptStore
import schema
from suppliers import SupplierStore


def seed(path):
    # 商品名、ケース入数、通常の税込単価。5商品ごとに1分類。
    catalog = (
        ("方眼ノート A5", 10, 240),
        ("油性ペン 黒", 12, 140),
        ("消しゴム 小", 20, 90),
        ("クリアファイル 青", 10, 100),
        ("ふせん 角型", 12, 180),
        ("収納バスケット", 6, 880),
        ("玄関マット", 2, 1380),
        ("折りたたみ傘", 6, 1280),
        ("木製ハンガー", 10, 320),
        ("卓上時計", 1, 1980),
        ("マグカップ 白", 6, 680),
        ("保存容器 角型", 12, 460),
        ("計量スプーン", 10, 300),
        ("キッチンクロス", 6, 390),
        ("竹製トレー", 5, 1100),
        ("マウスパッド", 10, 680),
        ("充電ケーブル 1m", 12, 980),
        ("タブレットスタンド", 2, 2480),
        ("デスクライト", 1, 3980),
        ("ケーブルホルダー", 20, 250),
        ("清掃スポンジ", 24, 120),
        ("毛先ブラシ", 10, 350),
        ("床用ワイパー", 5, 880),
        ("清掃クロス", 12, 280),
        ("ハンディモップ", 6, 550),
        ("梱包テープ", 6, 320),
        ("紙袋 小", 20, 60),
        ("商品ラベル", 10, None),
        ("レジ用ロール紙", 5, 180),
        ("封かんシール", 12, 220),
    )
    products = [
        InitialProduct(i + 2, f"DM{i+1:04}", f"架空・{name}", size, 5,
                       0 if i >= 27 else i % 4 + 2, sale_unit_price_yen=price)
        for i, (name, size, price) in enumerate(catalog)
    ]
    with closing(SupplierStore(path)) as suppliers:
        vendors = [
            suppliers.add_supplier(f"架空仕入先・{name}")
            for name in ("青葉文具卸", "日和生活雑貨", "花雲台所用品", "星庭オフィス用品", "風音店舗資材")
        ]
    with closing(InventoryStore(path)) as stock, closing(ReceiptStore(path)) as receipts:
        stock.import_products(products)

        def latest(code):
            return stock.list_stock_history(product_code=code, limit=1).items[0].id

        # 清掃用品と梱包・店舗用品は同じ店舗資材卸から仕入れる。
        supplier_for_group = (0, 1, 2, 3, 4, 4)
        for i, item in enumerate(products[:27]):
            receipts.receive(item.code, 1, 2, supplier_id=vendors[supplier_for_group[i // 5]].id,
                             purchase_total_yen=(item.case_size + 2) * item.sale_unit_price_yen * 3 // 5)
            if i == 0:
                receipts.revise_procurement(latest(item.code), expected_revision_no=0,
                                            purchase_total_yen=1680, reason="デモの金額訂正")
            price = None if i in (1, 7, 13) else 0 if i == 2 else item.sale_unit_price_yen
            quantity = item.stock + item.case_size - 1 if i in (3, 6, 9) else 2
            stock.ship(item.code, quantity, shipment_kind="SALE", sale_unit_price_yen=price)
            if i == 0:
                stock.confirm_sale_price(latest(item.code), expected_revision_no=0,
                                         sale_unit_price_yen=220)
        stock.ship(products[4].code, 3, shipment_kind="VENDING_RESTOCK")
        stock.ship(products[5].code, 1, shipment_kind="OTHER", other_reason="店頭展示用（架空）")
        stock.adjust_stock(products[8].code, -1, "DAMAGE")
        stock.adjust_stock(products[10].code, 2, "INVENTORY_COUNT")
        code = products[11].code
        stock.ship(code, 1, shipment_kind="SALE", sale_unit_price_yen=400)
        stock.cancel_shipment(latest(code))
        stock.deactivate_product(products[-1].code)


def prepare_database():
    path = demo_paths.database()
    demo_paths.plain(path.parent).mkdir(parents=True, exist_ok=True)
    if not os.path.lexists(path):
        if any(os.path.lexists(str(path) + ext) for ext in ("-wal", "-shm", "-journal")):
            raise ValueError("デモDBの付随ファイルが残っています。自動作成を中止しました。")
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=".seed-") as temp:
            staged = Path(temp) / path.name
            schema.create_v4_database(staged, demo=True)
            seed(staged)
            backup.validate_database(staged)
            # Windows rename refuses to replace a concurrent winner.
            try:
                staged.rename(path)
            except FileExistsError:
                pass
    demo_paths.check_db(path, "ro")
    return path
