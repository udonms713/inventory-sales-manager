"""v4 product lifecycle rules; SQL predicates are shared with migration validation."""

MAX_INTEGER = 2**63 - 1
ACTIVE_COLUMN = "is_active INTEGER NOT NULL DEFAULT 1 CHECK(typeof(is_active) = 'integer' AND is_active IN (0, 1))"
ORIGINAL_KINDS = "'opening', 'receipt', 'shipment', 'adjustment'"


def pending_after(opening, before):
    return f"""EXISTS(
        SELECT 1 FROM stock_movements later
        WHERE later.product_code = {opening}.product_code
          AND later.id > {opening}.id AND later.id < {before}
          AND later.kind != 'reversal'
          AND NOT EXISTS(SELECT 1 FROM stock_movements undo
              WHERE undo.reversal_of_id = later.id AND undo.id < {before}))"""


def invalid_reversal(reversal="r", original="m"):
    r, m = reversal, original
    return f"""({m}.id IS NULL OR {r}.product_code IS NOT {m}.product_code
        OR {m}.kind NOT IN ({ORIGINAL_KINDS}) OR {r}.id <= {m}.id
        OR typeof(-{m}.quantity_delta) != 'integer'
        OR {r}.quantity_delta IS NOT -{m}.quantity_delta
        OR ({r}.quantity_delta = 0 AND ({m}.kind != 'opening' OR {m}.quantity_delta != 0))
        OR ({m}.kind = 'opening' AND {pending_after(m, r + '.id')}))"""


def balance(code):
    # Window order is essential: unordered SUM can overflow on a valid ledger.
    return f"""COALESCE((SELECT running FROM (
        SELECT id, SUM(quantity_delta) OVER (ORDER BY id ROWS UNBOUNDED PRECEDING) AS running
        FROM stock_movements WHERE product_code = {code}
    ) ORDER BY id DESC LIMIT 1), 0)"""


def definitions(base):
    """Derive v4 without changing any canonical v1/v2/v3 definition."""
    for name, sql in base:
        if name == "products":
            head, tail = sql.rsplit(")", 1)
            sql = head.rstrip() + ",\n" + ACTIVE_COLUMN + ")" + tail
        elif name == "product_revisions":
            sql = sql.replace("UNIQUE(product_code, id)", ACTIVE_COLUMN + ", UNIQUE(product_code, id)")
        elif name == "stock_movements":
            sql = sql.replace("CHECK(kind = 'opening' OR quantity_delta != 0)",
                              "CHECK(kind IN ('opening', 'reversal') OR quantity_delta != 0)")
        elif name in ("product_revisions_no_delete", "stock_movements_no_delete"):
            table = name.removesuffix("_no_delete")
            sql = f"""CREATE TRIGGER {name} BEFORE DELETE ON {table}
                WHEN EXISTS(SELECT 1 FROM products WHERE code = OLD.product_code)
                BEGIN SELECT RAISE(ABORT, 'history requires whole-product deletion'); END"""
        elif name in ("shipment_revisions_no_delete", "receipt_procurement_no_delete"):
            table, key = (("shipment_revisions", "shipment_movement_id") if name.startswith("shipment")
                          else ("receipt_procurement_revisions", "receipt_movement_id"))
            sql = f"""CREATE TRIGGER {name} BEFORE DELETE ON {table}
                WHEN NOT EXISTS(SELECT 1 FROM stock_movements m
                    WHERE m.id = OLD.{key}
                    AND NOT EXISTS(SELECT 1 FROM products p WHERE p.code = m.product_code))
                BEGIN SELECT RAISE(ABORT, 'history requires whole-product deletion'); END"""
        yield name, sql

    yield "products_guard_insert", """
        CREATE TRIGGER products_guard_insert BEFORE INSERT ON products BEGIN
            SELECT RAISE(ABORT, 'product replacement is forbidden')
                WHERE EXISTS(SELECT 1 FROM products WHERE code = NEW.code);
            SELECT RAISE(ABORT, 'initial stock requires an opening movement') WHERE NEW.stock != 0;
        END
    """
    yield "products_code_immutable", """
        CREATE TRIGGER products_code_immutable BEFORE UPDATE OF code ON products
        WHEN NEW.code IS NOT OLD.code
        BEGIN SELECT RAISE(ABORT, 'product code is immutable'); END
    """
    yield "products_stock_guard", f"""
        CREATE TRIGGER products_stock_guard BEFORE UPDATE OF stock ON products
        WHEN NEW.stock IS NOT {balance('OLD.code')}
        BEGIN SELECT RAISE(ABORT, 'stock must equal its ledger'); END
    """
    yield "products_state_history", """
        CREATE TRIGGER products_state_history AFTER UPDATE OF is_active ON products
        WHEN NEW.is_active != OLD.is_active BEGIN
            INSERT INTO product_revisions
                (product_code, operation, business_date, recorded_at, name, case_size,
                 reorder_point, sale_unit_price_yen, is_active)
            VALUES (NEW.code, 'update', date('now', '+9 hours'),
                    strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), NEW.name, NEW.case_size,
                    NEW.reorder_point, NEW.sale_unit_price_yen, NEW.is_active);
        END
    """
    yield "product_revisions_state_guard", """
        CREATE TRIGGER product_revisions_state_guard BEFORE INSERT ON product_revisions
        WHEN NOT EXISTS(SELECT 1 FROM products WHERE code = NEW.product_code AND is_active = NEW.is_active)
        BEGIN SELECT RAISE(ABORT, 'revision must record current product state'); END
    """
    yield "stock_movements_guard_insert", f"""
        CREATE TRIGGER stock_movements_guard_insert AFTER INSERT ON stock_movements BEGIN
            SELECT RAISE(ABORT, 'movement ID must follow existing movements')
                WHERE NEW.id <= 0 OR EXISTS(SELECT 1 FROM stock_movements WHERE id > NEW.id);
            SELECT RAISE(ABORT, 'movement requires a product and its revision') WHERE NOT EXISTS(
                SELECT 1 FROM products p JOIN product_revisions v ON v.product_code = p.code
                WHERE p.code = NEW.product_code AND v.id = NEW.product_revision_id);
            SELECT RAISE(ABORT, 'inactive product cannot receive new stock operations')
                WHERE NEW.kind != 'reversal' AND EXISTS(
                    SELECT 1 FROM products WHERE code = NEW.product_code AND is_active = 0);
            SELECT RAISE(ABORT, 'opening must be the first movement')
                WHERE NEW.kind = 'opening' AND EXISTS(SELECT 1 FROM stock_movements
                    WHERE product_code = NEW.product_code AND id < NEW.id);
            SELECT RAISE(ABORT, 'invalid formal cancellation') WHERE EXISTS(
                SELECT 1 FROM stock_movements r LEFT JOIN stock_movements m ON m.id = r.reversal_of_id
                WHERE r.id = NEW.id AND r.kind = 'reversal' AND {invalid_reversal()});
            SELECT RAISE(ABORT, 'stock is outside the integer range') WHERE
                typeof({balance('NEW.product_code')}) != 'integer'
                OR {balance('NEW.product_code')} NOT BETWEEN 0 AND {MAX_INTEGER};
            UPDATE products SET stock = {balance('NEW.product_code')} WHERE code = NEW.product_code;
        END
    """
    yield "products_guard_delete", f"""
        CREATE TRIGGER products_guard_delete BEFORE DELETE ON products BEGIN
            SELECT RAISE(ABORT, 'product stock must be zero') WHERE OLD.stock != 0;
            SELECT RAISE(ABORT, 'product has uncancelled movements') WHERE EXISTS(
                SELECT 1 FROM stock_movements m WHERE m.product_code = OLD.code AND m.kind != 'reversal'
                AND NOT EXISTS(SELECT 1 FROM stock_movements r WHERE r.reversal_of_id = m.id));
            SELECT RAISE(ABORT, 'product has invalid cancellations') WHERE EXISTS(
                SELECT 1 FROM stock_movements r LEFT JOIN stock_movements m ON m.id = r.reversal_of_id
                WHERE r.product_code = OLD.code AND r.kind = 'reversal' AND {invalid_reversal()});
            SELECT RAISE(ABORT, 'product ledger is not zero') WHERE {balance('OLD.code')} != 0;
        END
    """
    yield "products_delete_history", """
        CREATE TRIGGER products_delete_history AFTER DELETE ON products BEGIN
            DELETE FROM shipment_revisions WHERE shipment_movement_id IN
                (SELECT id FROM stock_movements WHERE product_code = OLD.code);
            DELETE FROM receipt_procurement_revisions WHERE receipt_movement_id IN
                (SELECT id FROM stock_movements WHERE product_code = OLD.code);
            DELETE FROM stock_movements WHERE product_code = OLD.code AND kind = 'reversal';
            DELETE FROM stock_movements WHERE product_code = OLD.code;
            DELETE FROM product_revisions WHERE product_code = OLD.code;
        END
    """


def validate_history(connection):
    """Validate legacy input or v4 data without modifying any row or pragma."""
    invalid = connection.execute(f"""
        SELECT r.id FROM stock_movements r LEFT JOIN stock_movements m ON m.id = r.reversal_of_id
        WHERE r.kind = 'reversal' AND {invalid_reversal()} ORDER BY r.id LIMIT 1
    """).fetchone()
    if invalid is not None:
        raise ValueError(f"取消履歴ID {invalid[0]} の対応が不正です。")
    products = {row[0]: row[1] for row in connection.execute("SELECT code, stock FROM products")}
    balances, seen, openings = dict.fromkeys(products, 0), set(), set()
    for row in connection.execute("SELECT id, product_code, kind, quantity_delta FROM stock_movements ORDER BY id"):
        identifier, code, kind, delta = row
        if identifier <= 0 or code not in products or type(delta) is not int:
            raise ValueError("在庫履歴ID・商品・数量が不正です。")
        if kind == 'opening':
            if code in seen or code in openings:
                raise ValueError("初期在庫は商品の最初の在庫履歴である必要があります。")
            openings.add(code)
        seen.add(code)
        balances[code] += delta
        if not 0 <= balances[code] <= MAX_INTEGER:
            raise ValueError("在庫履歴の途中残高が整数範囲外です。")
    if balances != products:
        raise ValueError("現在庫と在庫履歴の合計が一致しません。")
